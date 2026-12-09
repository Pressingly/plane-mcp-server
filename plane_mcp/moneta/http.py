"""Cognito HTTP server for the devstack (Moneta fork).

``plane_mcp.__main__``'s http mode delegates here when :func:`enabled` is true
(``COGNITO_USER_POOL_ID`` set). FastMCP's ``AWSCognitoProvider`` is the sole auth
layer: it turns the service into a full OAuth 2.0 authorization server (DCR shim +
RFC 8414/9728 discovery + ``/authorize`` / ``/auth/callback`` / ``/token`` proxied
to Cognito), so MCP clients (Claude Desktop, Cursor) OAuth automatically. The
validated Cognito access token is JWKS-verified per request; the captured
**id_token** is forwarded to Plane's API (see :mod:`plane_mcp.moneta.client`) so
Plane provisions the same user as the web login through Traefik + mPass.

JSON logging is duplicated here (not imported from ``plane_mcp.__main__``) on
purpose: keeping the fork self-contained avoids import cycles and recurring merge
conflicts on the upstream entrypoint.
"""

from __future__ import annotations

import json
import logging
import os
import sys
from contextlib import asynccontextmanager
from datetime import datetime, timezone

import uvicorn
from fastmcp import FastMCP
from mcp.types import Icon
from starlette.applications import Starlette
from starlette.middleware.cors import CORSMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Mount, Route

from plane_mcp.moneta.cognito import PlaneCognitoProvider
from plane_mcp.moneta.header_guard import InternalCallerGuard
from plane_mcp.moneta.issuer import (
    ISSUER_ENV,
    PlaneIssuerProvider,
    configured_issuer,
    issuer_env_problems,
    issuer_mode,
    platform_mode,
)
from plane_mcp.moneta.redact import Redactor
from plane_mcp.moneta.storage import build_oauth_storage
from plane_mcp.server import _configured, get_header_mcp

logger = logging.getLogger("fastmcp.plane_mcp.moneta")

_DEFAULT_HTTP_PORT = 8211
# Cognito sends no refresh_expires_in, so fastmcp falls back to this for the
# session's refresh lifetime and its Valkey retention. fastmcp 3.4 raised the
# default from 30 days to 1 year; this keeps the 30-day cap plane-mcp had on 3.2.
_REFRESH_TOKEN_FALLBACK_SECONDS = 30 * 24 * 60 * 60


def enabled() -> bool:
    """True when the Cognito HTTP path should handle ``http`` mode: ``COGNITO_USER_POOL_ID`` or, FOSS-891,
    ``OIDC_ISSUER_URL`` (see :mod:`plane_mcp.moneta.issuer`)."""
    on = platform_mode()
    logger.debug(
        "Cognito http mode %s (COGNITO_USER_POOL_ID %s, %s %s)",
        "enabled" if on else "disabled",
        "set" if os.getenv("COGNITO_USER_POOL_ID", "").strip() else "unset",
        ISSUER_ENV,
        "set" if issuer_mode() else "unset",
    )
    return on


def _allowed_client_redirect_uris() -> list[str] | None:
    """Parse MCP_ALLOWED_CLIENT_REDIRECT_URIS (comma-separated; fnmatch wildcards).

    Unset/empty → None, so SMBs can deploy with any MCP client without
    pre-configuring callback URLs. Registration then accepts any redirect_uri
    except unsafe schemes (javascript:, data:, file:, vbscript:). /authorize
    accepts the client's registered URI (loopback on any port), with two
    exceptions: a client stored with a pattern list is held to that list, and
    the OIDC_CLIENT_ID itself, used without registering, accepts any safe URI.

    A list is enforced at both /register and /authorize and replaces every
    stored client's patterns, including clients registered while it was unset.
    """
    raw = os.getenv("MCP_ALLOWED_CLIENT_REDIRECT_URIS", "").strip()
    if not raw:
        logger.warning(
            "MCP_ALLOWED_CLIENT_REDIRECT_URIS is unset — dynamic client registration "
            "accepts any redirect_uri. Set an allow-list for hardened deployments."
        )
        return None
    allowed = [uri.strip() for uri in raw.split(",") if uri.strip()]
    return allowed or None


def _required_scopes() -> list[str]:
    """OAuth scopes requested upstream from Cognito (space- or comma-separated).

    Default is ``openid`` only — Cognito puts ``email`` / ``cognito:username`` in
    the id_token of the auth-code flow with just ``openid``, which is all the Plane
    identity relay needs. Requesting ``email`` / ``profile`` against a client that
    doesn't enable them fails with ``invalid_scope``. Opt in via MCP_OIDC_SCOPES.
    """
    raw = os.getenv("MCP_OIDC_SCOPES", "").strip()
    if not raw:
        return ["openid"]
    scopes = [s.strip() for s in raw.replace(",", " ").split() if s.strip()]
    return scopes or ["openid"]


def _presence(value: str | None) -> str:
    """``set`` or ``unset``: how startup logs report an identifier that must not reach them."""
    return "set" if value else "unset"


def get_cognito_http_mcp() -> FastMCP:
    """Build the FastMCP instance whose sole auth layer is the Cognito provider."""
    client_secret = os.getenv("OIDC_CLIENT_SECRET", "")
    jwt_signing_key = os.getenv("MCP_JWT_SIGNING_KEY") or None
    if issuer_mode():
        return _mcp_with(_issuer_provider(jwt_signing_key))

    provider = PlaneCognitoProvider(
        user_pool_id=os.environ["COGNITO_USER_POOL_ID"],
        aws_region=os.environ["COGNITO_AWS_REGION"],
        client_id=os.environ["OIDC_CLIENT_ID"],
        client_secret=client_secret,
        base_url=os.environ["MCP_BASE_URL"],
        redirect_path="/auth/callback",
        required_scopes=_required_scopes(),
        allowed_client_redirect_uris=_allowed_client_redirect_uris(),
        # Cognito User Pools don't honor RFC 8707 Resource Indicators; forwarding
        # `resource` on /authorize without it echoed on /token makes Cognito return
        # invalid_grant. MCP clients still send it to FastMCP; we don't pass it on.
        forward_resource=False,
        # None → FastMCP keeps its encrypted-file default (see moneta.storage).
        client_storage=build_oauth_storage(),
        jwt_signing_key=jwt_signing_key,
        fallback_refresh_token_expiry_seconds=_REFRESH_TOKEN_FALLBACK_SECONDS,
    )
    upstream_auth_url = os.getenv("COGNITO_UPSTREAM_AUTH_URL", "").strip()
    if upstream_auth_url:
        provider._upstream_authorization_endpoint = upstream_auth_url
    upstream_token_url = os.getenv("COGNITO_UPSTREAM_TOKEN_URL", "").strip()
    if upstream_token_url:
        provider._upstream_token_endpoint = upstream_token_url
    logger.info(
        "Cognito provider: pool=%s region=%s client_id=%s base_url=%s scopes=%s redirect_uris=%s secret=%s "
        "signing_key=%s storage=%s plane_base_url=%s",
        _presence(os.environ["COGNITO_USER_POOL_ID"]),
        os.environ["COGNITO_AWS_REGION"],
        _presence(os.environ["OIDC_CLIENT_ID"]),
        os.environ["MCP_BASE_URL"],
        _required_scopes(),
        _allowed_client_redirect_uris(),
        _presence(client_secret),
        _presence(jwt_signing_key),
        "valkey" if os.getenv("MCP_OAUTH_STORAGE_URL", "").strip() else "file",
        os.getenv("PLANE_INTERNAL_BASE_URL") or os.getenv("PLANE_BASE_URL", "https://api.plane.so"),
    )
    return _mcp_with(provider)


def _issuer_provider(jwt_signing_key: str | None) -> PlaneIssuerProvider:
    """FOSS-891: the same provider against an OIDC issuer (the central broker), as a public PKCE client."""
    provider = PlaneIssuerProvider(
        issuer=configured_issuer(),
        client_id=os.environ["OIDC_CLIENT_ID"],
        base_url=os.environ["MCP_BASE_URL"],
        redirect_path="/auth/callback",
        allowed_client_redirect_uris=_allowed_client_redirect_uris(),
        client_storage=build_oauth_storage(),
        jwt_signing_key=jwt_signing_key,
        fallback_refresh_token_expiry_seconds=_REFRESH_TOKEN_FALLBACK_SECONDS,
    )
    logger.info(
        "Issuer provider: issuer=%s client_id=%s base_url=%s redirect_uris=%s storage=%s plane_base_url=%s",
        configured_issuer(),
        _presence(os.environ["OIDC_CLIENT_ID"]),
        os.environ["MCP_BASE_URL"],
        _allowed_client_redirect_uris(),
        "valkey" if os.getenv("MCP_OAUTH_STORAGE_URL", "").strip() else "file",
        os.getenv("PLANE_INTERNAL_BASE_URL") or os.getenv("PLANE_BASE_URL", "https://api.plane.so"),
    )
    return provider


def _mcp_with(provider: PlaneCognitoProvider) -> FastMCP:
    mcp = FastMCP(
        "Plane MCP Server (Cognito http)",
        icons=[Icon(src="https://plane.so/favicon.ico", alt="Plane MCP Server")],
        website_url="https://plane.so",
        auth=provider,
    )
    return _configured(mcp)


class _JSONFormatter(logging.Formatter):
    """JSON log formatter (duplicated from upstream __main__ to avoid coupling), with ids redacted."""

    def __init__(self, redact: Redactor) -> None:
        super().__init__()
        self._redact = redact

    def format(self, record: logging.LogRecord) -> str:
        log_entry = {
            "timestamp": datetime.fromtimestamp(record.created, tz=timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        if record.exc_info and record.exc_info[1]:
            log_entry["error"] = {
                "type": type(record.exc_info[1]).__name__,
                "message": str(record.exc_info[1]),
            }
        return self._redact(json.dumps(log_entry))


_VALID_LOG_LEVELS: dict[str, int] = {
    "DEBUG": logging.DEBUG,
    "INFO": logging.INFO,
    "WARNING": logging.WARNING,
    "ERROR": logging.ERROR,
    "CRITICAL": logging.CRITICAL,
}


def _resolve_log_level() -> int:
    raw = os.getenv("MCP_LOG_LEVEL", "").strip().upper()
    return _VALID_LOG_LEVELS.get(raw, logging.INFO)


def _configure_logging() -> None:
    level = _resolve_log_level()
    redact = Redactor.from_env()
    for name in ("fastmcp", "uvicorn", "uvicorn.error"):
        target = logging.getLogger(name)
        for handler in target.handlers[:]:
            target.removeHandler(handler)
        handler = logging.StreamHandler(sys.stderr)
        handler.setFormatter(_JSONFormatter(redact))
        target.addHandler(handler)
        target.setLevel(level)
        target.propagate = False


def _resolve_http_port() -> int:
    raw = os.getenv("MCP_HTTP_PORT", "").strip()
    if not raw:
        return _DEFAULT_HTTP_PORT
    try:
        port = int(raw)
    except ValueError:
        logger.warning("MCP_HTTP_PORT=%r is not an integer; using default %d", raw, _DEFAULT_HTTP_PORT)
        return _DEFAULT_HTTP_PORT
    if not (1 <= port <= 65535):
        logger.warning("MCP_HTTP_PORT=%d is out of range; using default %d", port, _DEFAULT_HTTP_PORT)
        return _DEFAULT_HTTP_PORT
    return port


def _resolve_cors_origins() -> list[str]:
    raw = os.getenv("MCP_ALLOWED_ORIGINS", "").strip()
    if raw:
        origins = [o.strip() for o in raw.split(",") if o.strip()]
        if origins:
            return origins
    return ["*"]


def validate_env() -> None:
    """Fail fast if the Cognito HTTP env contract isn't satisfied."""
    upstream = (ISSUER_ENV,) if issuer_mode() else ("COGNITO_USER_POOL_ID", "COGNITO_AWS_REGION")
    required = ("MCP_BASE_URL", *upstream, "OIDC_CLIENT_ID")
    missing = [name for name in required if not os.getenv(name, "").strip()]
    if missing:
        raise ValueError("Cognito http mode is missing required env vars: " + ", ".join(missing))
    if issuer_mode() and (problems := issuer_env_problems()):
        raise ValueError("Cognito http mode with an OIDC issuer: " + "; ".join(problems))
    # AWSCognitoProvider needs entropy for FastMCP-issued JWTs: a confidential
    # client supplies OIDC_CLIENT_SECRET (FastMCP derives the key from it); a
    # public/PKCE client must supply MCP_JWT_SIGNING_KEY explicitly.
    if not os.getenv("OIDC_CLIENT_SECRET", "").strip() and not os.getenv("MCP_JWT_SIGNING_KEY", "").strip():
        raise ValueError(
            "Cognito http mode requires OIDC_CLIENT_SECRET (confidential client) "
            "or MCP_JWT_SIGNING_KEY (public/PKCE client)."
        )
    if os.getenv("MCP_ENV", "").strip().lower() == "production" and not os.getenv("MCP_OAUTH_STORAGE_URL", "").strip():
        logger.warning(
            "MCP_OAUTH_STORAGE_URL is unset in production — OAuth state lives on "
            "the container filesystem and is lost on recreation. Point it at a "
            "Valkey/Redis URL (e.g. redis://valkey:6379/12)."
        )


async def healthz(_request: Request) -> JSONResponse:
    return JSONResponse({"status": "ok"})


def build_app(cognito_app: Starlette, header_app: Starlette) -> Starlette:
    """The served app: health check, the PAT header route behind its guard, and Cognito OAuth."""

    @asynccontextmanager
    async def lifespan(app):
        async with cognito_app.lifespan(cognito_app):
            async with header_app.lifespan(header_app):
                yield

    app = Starlette(
        routes=[
            Route("/healthz", healthz, methods=["GET"]),
            # PAT-header mode stays available alongside Cognito OAuth.
            # InternalCallerGuard refuses proxied callers once it reaches plane-api directly.
            Mount("/http/api-key", app=InternalCallerGuard(header_app)),
            # AWSCognitoProvider publishes /.well-known/* on the mounted app.
            Mount("/", app=cognito_app),
        ],
        lifespan=lifespan,
    )
    app.add_middleware(
        CORSMiddleware,
        allow_origins=_resolve_cors_origins(),
        allow_credentials=False,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    return app


def _oauth_http_app():
    """The OAuth app; a startup failure exits with the Cognito ids redacted, since a traceback bypasses logging."""
    try:
        return get_cognito_http_mcp().http_app(stateless_http=True)
    except Exception as error:  # noqa: BLE001 — any discovery or config failure ends startup
        sys.exit(Redactor.from_env()(f"plane-mcp: OAuth provider setup failed: {type(error).__name__}: {error}"))


def run() -> None:
    """Validate env, build the Starlette app, and serve it with uvicorn.

    Logging is configured first so the provider's construction-time lines
    (OIDC discovery) already go through the redacting formatter.
    """
    _configure_logging()
    validate_env()

    app = build_app(
        _oauth_http_app(),
        get_header_mcp().http_app(stateless_http=True),
    )

    port = _resolve_http_port()
    logger.info("Starting Cognito HTTP server on :%d (/mcp, /http/api-key/mcp, GET /healthz)", port)
    logger.info(
        "%s: register this callback URL for the upstream client: %s/auth/callback",
        ISSUER_ENV if issuer_mode() else "Cognito",
        os.environ["MCP_BASE_URL"].strip().rstrip("/"),
    )
    uvicorn.run(app, host="0.0.0.0", port=port, log_level="info", access_log=False, log_config=None)
