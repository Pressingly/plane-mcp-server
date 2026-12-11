"""Cognito provider that surfaces id-token identity to the Plane API relay.

Why this exists
---------------
FastMCP's stock ``AWSCognitoProvider`` validates the inbound Cognito **access
token** and filters its claims down to ``{sub, username, cognito:groups}``. Two
facts about Cognito access tokens make that insufficient for reaching the same
Plane user as the browser/cookie login:

* they carry **no ``email`` claim** at all, and
* for users federated from an external IdP, ``username`` is an opaque Cognito
  UUID rather than the ``cognito:username`` that oauth2-proxy (mPass) keys on.

``OAuthProxy`` exposes the right seam: :meth:`_extract_upstream_claims` is called
with the full Cognito token response (access_token + id_token + …) at exchange
*and* refresh time, and whatever it returns is sealed inside the FastMCP-signed
reference JWT and handed back at request time as
``AccessToken.claims["upstream_claims"]``. We decode the id_token there and stash
``email``, ``cognito:username``, and the raw id_token string;
:mod:`plane_mcp.moneta.client` then forwards that id_token to Plane as the Bearer
token, so Plane's Traefik + mPass chain provisions the same user as the web login.

Trust note
----------
The id_token is decoded **without signature verification**, which is safe here:

* it arrives directly from Cognito's token endpoint over the provider's own
  server-to-server TLS call — never from the MCP client, and
* the extracted values are re-sealed inside the FastMCP JWT whose signature *is*
  verified on every request before ``upstream_claims`` is read.

The inbound access token is still independently JWKS-verified on every request by
the stock verifier, so this adds no auth-bypass surface — it only enriches the
identity forwarded downstream.

This module imports no ``plane_mcp`` module other than the leaves
:mod:`plane_mcp.moneta.bearer`, :mod:`plane_mcp.moneta.refresh` and
:mod:`plane_mcp.moneta.session_log`, so it
stays import-cycle-free as the module other fork modules build on.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from functools import partial
from typing import Any, TypeVar

import httpx
import jwt
from authlib.integrations.httpx_client import AsyncOAuth2Client
from fastmcp.server.auth.auth import AccessToken
from fastmcp.server.auth.oauth_proxy.models import UpstreamTokenSet
from fastmcp.server.auth.providers.aws import AWSCognitoProvider
from fastmcp.utilities.logging import get_logger
from mcp.server.auth.provider import AuthorizationCode, RefreshToken, TokenError
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from starlette.routing import BaseRoute

from plane_mcp.moneta import session_log
from plane_mcp.moneta.bearer import VERIFIED, WRONG_TOKEN_USE, BearerVerdict, classify, jti_prefix, unclassified
from plane_mcp.moneta.refresh import (
    RecentRefreshes,
    UpstreamRefreshUnavailable,
    is_transient_upstream_failure,
    raise_for_throttling,
    with_retryable_token_endpoint,
)

logger = get_logger(__name__)

# Key under which FastMCP's OAuthProxy embeds whatever _extract_upstream_claims
# returns inside the signed reference JWT (read back in plane_mcp.moneta.client).
UPSTREAM_CLAIMS_KEY = "upstream_claims"
# Sub-keys inside that dict.
ID_TOKEN_KEY = "id_token"
EMAIL_CLAIM = "email"
COGNITO_USERNAME_CLAIM = "cognito:username"

# Floor for a corrected `expires_in`, so a token that is already at (or past) its
# `exp` still yields a positive lifetime instead of a negative one. A non-positive
# value would collapse the JTI-mapping TTL and drop the session's access-token
# reference (the upstream store floors its own TTL). The trade is a deliberate ≤60s window — for a
# token that arrives already expired, transparent refresh stays gated while JWKS
# validation already fails — after which the refresh grant recovers the session.
MIN_EXPIRES_IN_SECONDS = 60

# One shared prefix so `grep 'MCP session'` finds every line we add, and none of
# FastMCP's own identity-less refresh errors. Same lines as outline-mcp.
SESSION_REFRESH_CLIENT = "MCP session refresh failed (client)"
SESSION_REFRESH_BACKGROUND = "MCP session refresh failed (background)"
SESSION_REJECTED = "MCP session rejected (401)"
SESSION_REFRESH_TOKEN_UNKNOWN = "MCP session refresh token unknown"
SESSION_BEARER_REJECTED = "MCP session bearer rejected"
SESSION_ISSUED = "MCP session issued"
SESSION_ROTATED = "MCP session rotated"
SESSION_REVOKED = "MCP session token revoked"
SESSION_REVOKE_FAILED = "MCP session token revoke failed"

# Bounds the extra storage read made only to describe a failure, so a Valkey
# outage does not double the stall of a request that is already failing.
SESSION_LOOKUP_TIMEOUT_SECONDS = 1

# `_true_expires_in` truncates fractional seconds, so a lifetime the upstream
# already reported honestly comes back one second short. Treat that as a match
# and hand the original response straight through.
EXPIRES_IN_DRIFT_TOLERANCE_SECONDS = 1


def _true_expires_in(token_response: dict[str, Any]) -> int | None:
    """Real remaining lifetime of the upstream access token, from its own ``exp``.

    ``mpass-auth-proxy`` reports ``SESSION_COOKIE_MAX_AGE_SECONDS`` (7 days) as
    ``expires_in`` because oauth2-proxy — the session authority for the browser
    flow — trusts that value for its cookie lifetime. The Cognito access token
    underneath still expires in one hour.

    On the MCP path the session authority is FastMCP's ``OAuthProxy``, which keys
    renewal off ``expires_in``: it stores ``expires_at = now + expires_in`` and
    stamps the token it issues to the MCP client with the same lifetime. With the
    7-day value the stored expiry is a week out, so at the one-hour mark JWKS
    validation of the real token fails while the refresh gate stays shut — the
    request 401s and the MCP client is forced through a full interactive
    re-authorization. Deriving the value from the token's own ``exp`` restores the
    invariant: the client's token now expires when the upstream one does, and it
    renews through the refresh grant (which ``mpass-auth-proxy`` relays to Cognito)
    rather than re-authorizing. Note this makes the client-facing token hourly too;
    fastmcp's ``fastmcp_access_token_expiry_seconds`` could decouple the two, but it
    is deliberately left unset here.

    Returns ``None`` when the lifetime can't be determined, leaving the upstream
    value untouched.
    """
    access_token = token_response.get("access_token")
    if not isinstance(access_token, str) or not access_token:
        return None
    try:
        # Unverified by design, as elsewhere in this module: the response comes
        # from the provider's own server-to-server call, never from the client,
        # and this only reads a lifetime hint — the token is still JWKS-verified
        # on every request by the stock verifier.
        exp = jwt.decode(access_token, options={"verify_signature": False}).get("exp")
    except jwt.PyJWTError as exc:
        logger.warning("Could not decode upstream access_token to read exp: %s", exc)
        return None
    if not isinstance(exp, (int, float)):
        return None
    return max(int(exp - time.time()), MIN_EXPIRES_IN_SECONDS)


def _already_truthful(reported: Any, corrected: int) -> bool:
    """True when the upstream already reported the token's real lifetime."""
    if isinstance(reported, bool) or not isinstance(reported, (int, float)):
        return False
    return abs(reported - corrected) <= EXPIRES_IN_DRIFT_TOLERANCE_SECONDS


def _correct_expires_in(response: httpx.Response) -> httpx.Response:
    """authlib compliance hook rewriting ``expires_in`` to the token's real value.

    Registered for both the ``access_token_response`` and ``refresh_token_response``
    hooks: correcting only the first would let the refresh path re-store the
    inflated lifetime and wedge the session again an hour later.
    """
    if response.status_code != 200:
        return response
    try:
        body = response.json()
    except ValueError:
        return response
    if not isinstance(body, dict):
        return response

    corrected = _true_expires_in(body)
    if corrected is None or _already_truthful(body.get("expires_in"), corrected):
        return response

    logger.debug(
        "Corrected upstream expires_in %s → %d (from access_token exp)",
        body.get("expires_in"),
        corrected,
    )
    body["expires_in"] = corrected
    return httpx.Response(
        status_code=response.status_code,
        json=body,
        request=response.request,
    )


class PlaneCognitoProvider(AWSCognitoProvider):
    """``AWSCognitoProvider`` that forwards the upstream id_token's identity.

    Overrides that cooperate:

    * :meth:`_create_upstream_oauth_client` corrects the upstream ``expires_in``
      so the session renews instead of forcing an hourly re-authorization
      (see :func:`_true_expires_in`).
    * :meth:`_extract_upstream_claims` decodes the id_token at token-exchange
      time and returns ``{id_token, email, cognito:username}``.
    * :meth:`load_access_token` re-attaches that on **every inbound request**,
      read from the stored upstream token set. fastmcp 3.4 also copies the
      ``upstream_claims`` embedded in the issued JWT, but that copy is a snapshot
      from issuance: a transparent upstream refresh updates only the stored token
      set, so the JWT can carry an id_token older than the current one. Reading
      the store forwards the latest id_token, and failing closed when it is
      missing keeps :func:`plane_mcp.moneta.client.bearer_for` from falling back
      to the access token (no ``email``; opaque UUID ``sub`` for federated users),
      which would provision the wrong Plane account.
    * :meth:`exchange_refresh_token`, :meth:`load_refresh_token` and
      :meth:`get_routes` keep a client's refresh grant alive through overlapping
      refreshes and transient upstream failures (see :mod:`plane_mcp.moneta.refresh`).
    """

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._recent_refreshes = RecentRefreshes()

    def _create_upstream_oauth_client(self) -> AsyncOAuth2Client:
        """Attach the ``expires_in`` correction to every upstream token call.

        This is ``OAuthProxy``'s single factory for the authlib client used by
        both the authorization-code exchange and the refresh grant, so one
        registration covers every path that stores an upstream token lifetime.
        See :func:`_true_expires_in` for why the correction is needed.
        """
        client = super()._create_upstream_oauth_client()
        client.register_compliance_hook("access_token_response", _correct_expires_in)
        client.register_compliance_hook("refresh_token_response", _correct_expires_in)
        client.register_compliance_hook("refresh_token_response", raise_for_throttling)
        return client

    def get_routes(self, mcp_path: str | None = None) -> list[BaseRoute]:
        return with_retryable_token_endpoint(super().get_routes(mcp_path))

    async def load_refresh_token(self, client: OAuthClientInformationFull, refresh_token: str) -> RefreshToken | None:
        """Accept a refresh token rotated moments ago by an overlapping request.

        The SDK token handler loads the refresh token before exchanging it, so
        without this a duplicate arriving after its sibling finished is rejected
        with ``invalid_grant`` before :meth:`exchange_refresh_token` can replay.
        """
        replayed = self._recent_refreshes.refresh_token(refresh_token, client.client_id)
        if replayed is not None:
            return replayed
        loaded = await super().load_refresh_token(client, refresh_token)
        if loaded is None:
            _warn_session(
                SESSION_REFRESH_TOKEN_UNKNOWN, partial(self._describe_unknown_refresh, refresh_token, client.client_id)
            )
        return loaded

    def _describe_unknown_refresh(self, token: str, client_id: str | None) -> str:
        """Why a refresh token is not in the store, judged from the token alone.

        ``token_hash`` matches FastMCP's own ``Refresh token not found`` line and the
        ``predecessor=`` of an earlier ``MCP session rotated`` line when the client
        presented a refresh token that was already rotated.
        """
        verdict = self._classified(token, "refresh")
        fields = {
            "token_hash": session_log.fingerprint(token),
            "reason": _unknown_refresh_reason(verdict, client_id),
            "refresh_jti": jti_prefix(verdict.claims),
            "issued_ago": verdict.fields()["issued_ago"],
        }
        return session_log.describe_identity(_sealed_claims_in(verdict.claims), client_id=client_id, extra=fields)

    def _classified(self, token: str, token_use: str) -> BearerVerdict:
        """:func:`classify`, which must never turn a 401 or ``invalid_grant`` into a 500."""
        now = time.time()
        try:
            return classify(self.jwt_issuer, token, now, token_use)
        except Exception as exc:
            logger.warning("MCP session token not classified: token_use=%s error=%s", token_use, type(exc).__name__)
            return unclassified(token_use, now)

    async def exchange_refresh_token(
        self,
        client: OAuthClientInformationFull,
        refresh_token: RefreshToken,
        scopes: list[str],
    ) -> OAuthToken:
        """Refresh once per upstream session, answering overlapping duplicates alike.

        Serialised on the per-upstream-token lock FastMCP's transparent refresh
        already uses. A request that queued behind a sibling presenting the same
        refresh token gets that sibling's tokens: the stored refresh token was
        rotated away, so a second exchange could only fail.
        """
        replayed = self._replayed_tokens(refresh_token, client)
        if replayed is not None:
            return replayed
        upstream_token_id = await self._upstream_token_id_of(refresh_token.token, "refresh")
        if upstream_token_id is None:
            return await self._logged_exchange(client, refresh_token, scopes, upstream_token_id)
        async with self._get_refresh_lock(upstream_token_id):
            replayed = self._replayed_tokens(refresh_token, client)
            if replayed is not None:
                return replayed
            tokens = await self._logged_exchange(client, refresh_token, scopes, upstream_token_id)
            self._recent_refreshes.record(refresh_token, tokens)
            return tokens

    async def _logged_exchange(
        self,
        client: OAuthClientInformationFull,
        refresh_token: RefreshToken,
        scopes: list[str],
        upstream_token_id: str | None,
    ) -> OAuthToken:
        started = time.monotonic()
        tokens = await self._exchange_with_upstream(client, refresh_token, scopes, upstream_token_id)
        elapsed = time.monotonic() - started
        _log_session(
            logging.INFO,
            SESSION_ROTATED,
            partial(self._describe_issued, client.client_id, tokens, refresh_token.token, elapsed),
        )
        return tokens

    async def exchange_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: AuthorizationCode
    ) -> OAuthToken:
        tokens = await super().exchange_authorization_code(client, authorization_code)
        _log_session(logging.INFO, SESSION_ISSUED, partial(self._describe_issued, client.client_id, tokens))
        return tokens

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        """Log every revocation: a revoked refresh token is otherwise indistinguishable from a lost one."""
        try:
            await super().revoke_token(token)
        except Exception as exc:
            _warn_session(SESSION_REVOKE_FAILED, partial(_describe_revoke_failure, token, exc))
            raise
        _log_session(logging.INFO, SESSION_REVOKED, partial(_describe_revoked, token))

    def _describe_issued(
        self,
        client_id: str | None,
        tokens: OAuthToken,
        predecessor: str | None = None,
        duration_seconds: float | None = None,
    ) -> str:
        """Joins the issuance to later rejections: ``access_jti`` and ``refresh`` match their 401/refresh lines."""
        access = self._verified_payload(tokens.access_token, "access") or {}
        fields = {
            "access_jti": jti_prefix(access),
            "refresh": session_log.fingerprint(tokens.refresh_token) if tokens.refresh_token else None,
            "predecessor": session_log.fingerprint(predecessor) if predecessor else None,
            "expires_in": tokens.expires_in,
            "exchange_ms": None if duration_seconds is None else int(duration_seconds * 1000),
        }
        return session_log.describe_identity(_sealed_claims_in(access), client_id=client_id, extra=fields)

    def _replayed_tokens(self, refresh_token: RefreshToken, client: OAuthClientInformationFull) -> OAuthToken | None:
        replayed = self._recent_refreshes.tokens(refresh_token.token, client.client_id)
        if replayed is not None:
            logger.info(
                "Replayed tokens for a refresh token rotated moments ago (client=%s)",
                session_log.loggable_client_id(client.client_id),
            )
        return replayed

    async def _upstream_token_id_of(self, token: str, token_use: str) -> str | None:
        payload = self._verified_payload(token, token_use)
        return await self._upstream_token_id_for(payload) if payload else None

    def _verified_payload(self, token: str, token_use: str) -> dict[str, Any] | None:
        try:
            return self.jwt_issuer.verify_token(token, expected_token_use=token_use)
        except Exception:
            return None

    async def _upstream_token_id_for(self, payload: dict[str, Any]) -> str | None:
        try:
            mapping = await self._jti_mapping_store.get(key=payload["jti"])
        except Exception:
            return None
        return mapping.upstream_token_id if mapping else None

    async def _exchange_with_upstream(
        self,
        client: OAuthClientInformationFull,
        refresh_token: RefreshToken,
        scopes: list[str],
        upstream_token_id: str | None,
    ) -> OAuthToken:
        """Run FastMCP's exchange, keeping a flaky upstream from voiding the grant.

        The base method raises ``invalid_grant`` for every upstream exception and
        writes nothing before the upstream call, so a transient failure leaves the
        client's refresh token valid for a retry.
        """
        try:
            return await super().exchange_refresh_token(client, refresh_token, scopes)
        except Exception as exc:
            transient = isinstance(exc, TokenError) and is_transient_upstream_failure(exc.__cause__)
            await self._log_client_refresh_failure(client, refresh_token.token, upstream_token_id, exc, transient)
            if not transient:
                raise
            raise UpstreamRefreshUnavailable("Upstream token endpoint unavailable; retry shortly") from exc

    async def _try_transparent_refresh(self, upstream_token_set: UpstreamTokenSet) -> UpstreamTokenSet:
        """Surface a failed in-request refresh; FastMCP logs it only at DEBUG before the 401."""
        try:
            return await super()._try_transparent_refresh(upstream_token_set)
        except Exception as exc:
            _warn_session(SESSION_REFRESH_BACKGROUND, partial(session_log.describe_failure, upstream_token_set, exc))
            raise

    async def _log_client_refresh_failure(
        self,
        client: OAuthClientInformationFull,
        token: str,
        upstream_token_id: str | None,
        exc: Exception,
        transient: bool,
    ) -> None:
        sealed_claims = self._sealed_upstream_claims(token, "refresh")
        try:
            token_set = await _bounded_lookup(self._stored_token_set(upstream_token_id))
            lookup: dict[str, str] = {}
        except asyncio.TimeoutError:
            token_set, lookup = None, {"session_lookup": "timeout"}

        def describe() -> str:
            failure = session_log.describe_failure(
                token_set, exc.__cause__ or exc, client_id=client.client_id, sealed_claims=sealed_claims
            )
            return f"{failure} {session_log.render({**lookup, 'retryable': _flag(transient)})}"

        _warn_session(SESSION_REFRESH_CLIENT, describe)

    async def _log_rejected_session(self, token: str) -> None:
        """Warn when a still-valid FastMCP token 401s because its upstream session failed.

        An expired or forged FastMCP token is routine (the client refreshes) and is
        logged at INFO with its reason (:mod:`plane_mcp.moneta.bearer`). A token that
        verifies points at the upstream side, including a session whose stored state
        is gone (a Valkey flush logs every user here).
        """
        bearer = self._classified(token, "access")
        if bearer.reason != VERIFIED:
            _log_session(
                _bearer_rejection_level(bearer.reason),
                SESSION_BEARER_REJECTED,
                lambda: session_log.render(bearer.fields()),
            )
            return
        payload = bearer.claims
        try:
            upstream_token_id, token_set = await _bounded_lookup(self._stored_session(payload))
            reason = _rejection_reason(upstream_token_id, token_set)
        except asyncio.TimeoutError:
            token_set, reason = None, "timeout"
        _warn_session(SESSION_REJECTED, partial(_describe_rejected, token_set, payload, reason))

    async def _stored_session(self, payload: dict[str, Any]) -> tuple[str | None, UpstreamTokenSet | None]:
        upstream_token_id = await self._upstream_token_id_for(payload)
        return upstream_token_id, await self._stored_token_set(upstream_token_id)

    async def _stored_token_set(self, upstream_token_id: str | None) -> UpstreamTokenSet | None:
        """Stored upstream token set, or ``None`` on any miss; never raises."""
        if upstream_token_id is None:
            return None
        try:
            return await self._upstream_token_store.get(key=upstream_token_id)
        except Exception:
            return None

    def _sealed_upstream_claims(self, token: str, token_use: str) -> dict[str, Any] | None:
        """``upstream_claims`` sealed in an issued FastMCP token, or ``None``; never raises."""
        return _sealed_claims_in(self._verified_payload(token, token_use) or {})

    async def _extract_upstream_claims(self, idp_tokens: dict[str, Any]) -> dict[str, Any] | None:
        id_token = idp_tokens.get(ID_TOKEN_KEY)
        if not isinstance(id_token, str) or not id_token:
            logger.warning(
                "Cognito token response has no id_token — Plane identity will fall "
                "back to the access token and may resolve the wrong user."
            )
            return None

        try:
            # Unverified by design (see module docstring): fresh from Cognito's
            # token endpoint, and re-sealed in the FastMCP-signed JWT.
            claims = jwt.decode(id_token, options={"verify_signature": False})
        except jwt.PyJWTError as exc:
            logger.warning("Failed to decode Cognito id_token: %s", exc)
            return None

        extracted: dict[str, Any] = {ID_TOKEN_KEY: id_token}
        email = claims.get(EMAIL_CLAIM)
        if isinstance(email, str) and email:
            extracted[EMAIL_CLAIM] = email
        cognito_username = claims.get(COGNITO_USERNAME_CLAIM)
        if isinstance(cognito_username, str) and cognito_username:
            extracted[COGNITO_USERNAME_CLAIM] = cognito_username
        logger.debug(
            "extract_upstream_claims: id_token_len=%d cognito:username=%s",
            len(id_token),
            extracted.get(COGNITO_USERNAME_CLAIM),
        )
        return extracted

    async def load_access_token(self, token: str) -> AccessToken | None:
        """Re-attach the upstream id_token to the validated access token.

        ``super().load_access_token`` (the token-swap) returns an ``AccessToken``
        built from the upstream Cognito *access* token, carrying at most the
        issuance-time ``upstream_claims`` snapshot from the JWT. We re-resolve the
        id_token from the stored token set and stash it under
        ``claims["upstream_claims"]`` where
        :func:`plane_mcp.moneta.client.bearer_for` reads it.

        Fail-closed: if the id_token can't be resolved we return ``None`` (the
        request 401s) rather than let the caller forward the Cognito access token,
        whose ``sub``/``username`` is an opaque UUID for federated users and would
        provision the wrong Plane account.
        """
        validated = await super().load_access_token(token)
        if validated is None:
            await self._log_rejected_session(token)
            return None

        upstream = await self._resolve_upstream_claims(token)
        if not upstream or not upstream.get(ID_TOKEN_KEY):
            logger.warning(
                "Cognito: could not resolve the upstream id_token for this session; "
                "refusing to forward the access token (would resolve the wrong Plane user). "
                "access-token sub=%s username=%s access_jti=%s",
                (validated.claims or {}).get("sub"),
                (validated.claims or {}).get("username"),
                jti_prefix(self._verified_payload(token, "access") or {}),
            )
            return None

        new_claims = dict(validated.claims or {})
        new_claims[UPSTREAM_CLAIMS_KEY] = upstream
        logger.debug(
            "load_access_token: attached id_token identity (cognito:username=%s) over access-token sub=%s",
            upstream.get(COGNITO_USERNAME_CLAIM),
            new_claims.get("sub"),
        )
        return validated.model_copy(update={"claims": new_claims})

    async def _resolve_upstream_claims(self, token: str) -> dict[str, Any] | None:
        """Resolve the stored Cognito token response for an issued FastMCP JWT.

        Mirrors ``OAuthProxy.load_access_token``'s JTI → upstream-token-store
        lookup, then runs :meth:`_extract_upstream_claims` over the raw token
        response (which carries the id_token). Returns ``None`` on any miss so the
        caller can fail closed.
        """
        try:
            payload = self.jwt_issuer.verify_token(token)
            jti = payload.get("jti") if isinstance(payload, dict) else getattr(payload, "jti", None)
            if not jti:
                logger.debug("resolve_upstream_claims: verified token has no jti")
                return None
            jti_mapping = await self._jti_mapping_store.get(key=jti)
            if not jti_mapping:
                logger.debug("resolve_upstream_claims: no JTI mapping for jti=%s (expired?)", str(jti)[:8])
                return None
            upstream_id = getattr(jti_mapping, "upstream_token_id", None)
            if upstream_id is None and isinstance(jti_mapping, dict):
                upstream_id = jti_mapping.get("upstream_token_id")
            if not upstream_id:
                logger.debug("resolve_upstream_claims: JTI mapping has no upstream_token_id (jti=%s)", str(jti)[:8])
                return None
            token_set = await self._upstream_token_store.get(key=upstream_id)
            raw = getattr(token_set, "raw_token_data", None) if token_set else None
            if raw is None and isinstance(token_set, dict):
                raw = token_set.get("raw_token_data")
            if not isinstance(raw, dict):
                logger.debug(
                    "resolve_upstream_claims: no raw_token_data on upstream token set (upstream_id=%s)",
                    upstream_id,
                )
                return None
            logger.debug(
                "resolve_upstream_claims: jti=%s upstream_id=%s id_token_present=%s",
                str(jti)[:8],
                upstream_id,
                bool(raw.get("id_token")),
            )
            return await self._extract_upstream_claims(raw)
        except Exception as exc:
            logger.warning("Cognito: failed to resolve upstream id_token: %s", exc)
            return None


def _log_session(level: int, message: str, describe: Callable[[], str]) -> None:
    """Log a session event; never raises, because callers sit inside ``except`` blocks."""
    if not logger.isEnabledFor(level):
        return
    try:
        context = describe()
    except Exception as exc:
        context = session_log.render({"context_error": type(exc).__name__})
    logger.log(level, "%s: %s", message, context)


def _warn_session(message: str, describe: Callable[[], str]) -> None:
    _log_session(logging.WARNING, message, describe)


_Found = TypeVar("_Found")


async def _bounded_lookup(lookup: Awaitable[_Found]) -> _Found:
    """Raises ``asyncio.TimeoutError`` after :data:`SESSION_LOOKUP_TIMEOUT_SECONDS`, nothing else."""
    return await asyncio.wait_for(lookup, timeout=SESSION_LOOKUP_TIMEOUT_SECONDS)


def _rejection_reason(upstream_token_id: str | None, token_set: UpstreamTokenSet | None) -> str:
    """Why a token that passed FastMCP's JWT checks was still refused."""
    if upstream_token_id is None:
        return "jti_unknown"
    if token_set is None:
        return "session_missing"
    return "upstream_rejected"


def _unknown_refresh_reason(verdict: BearerVerdict, client_id: str | None) -> str:
    """A verified refresh token the store lacks was rotated, revoked or evicted; its log history says which."""
    if verdict.reason != VERIFIED:
        return verdict.reason
    if verdict.claims.get("client_id") != client_id:
        return "client_mismatch"
    return "not_stored"


def _bearer_rejection_level(reason: str) -> int:
    """Only the SDK revocation probe presents a refresh token here, and nothing 401s for it."""
    return logging.DEBUG if reason == WRONG_TOKEN_USE else logging.INFO


def _describe_revoked(token: AccessToken | RefreshToken) -> str:
    return session_log.render(_revoked_fields(token))


def _describe_revoke_failure(token: AccessToken | RefreshToken, exc: Exception) -> str:
    return session_log.render({**_revoked_fields(token), "error": type(exc).__name__})


def _revoked_fields(token: AccessToken | RefreshToken) -> dict[str, str | None]:
    """An access token here holds the upstream Cognito token, whose hash joins no FastMCP line."""
    if isinstance(token, RefreshToken):
        return {
            "token_use": "refresh",
            "client_id": token.client_id,
            "token_hash": session_log.fingerprint(token.token),
        }
    return {"token_use": "access", "client_id": token.client_id}


def _sealed_claims_in(payload: dict[str, Any]) -> dict[str, Any] | None:
    claims = payload.get(UPSTREAM_CLAIMS_KEY)
    return claims if isinstance(claims, dict) else None


def _flag(value: bool) -> str:
    return "true" if value else "false"


def _describe_rejected(token_set: UpstreamTokenSet | None, payload: dict[str, Any], reason: str) -> str:
    extra = {"reason": reason, "access_jti": jti_prefix(payload)}
    if token_set is not None:
        return f"{session_log.describe_session(token_set)} {session_log.render(extra)}"
    lookup = "timeout" if reason == "timeout" else "missing"
    return session_log.describe_identity(
        _sealed_claims_in(payload), client_id=payload.get("client_id"), extra={"session_lookup": lookup, **extra}
    )
