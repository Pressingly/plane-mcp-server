"""FOSS-891: the Cognito provider run against an OIDC issuer (the central broker) instead of a Cognito pool."""

from __future__ import annotations

import pytest
from fastmcp.server.auth.oidc_proxy import OIDCConfiguration, OIDCProxy
from fastmcp.server.auth.providers.jwt import RSAKeyPair
from key_value.aio.stores.memory import MemoryStore

from plane_mcp.moneta import http
from plane_mcp.moneta.issuer import (
    IssuerTokenVerifier,
    PlaneIssuerProvider,
    issuer_env_problems,
    platform_mode,
)

ISSUER = "https://broker.example.test"
CLIENT = "fd-00000000-0000-4000-8000-000000000001"


@pytest.fixture
def issuer_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in ("COGNITO_USER_POOL_ID", "COGNITO_AWS_REGION", "OIDC_CLIENT_SECRET"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("OIDC_ISSUER_URL", ISSUER + "/")
    monkeypatch.setenv("OIDC_CLIENT_ID", CLIENT)
    monkeypatch.setenv("MCP_BASE_URL", "https://plane-mcp.example.test")
    monkeypatch.setenv("MCP_JWT_SIGNING_KEY", "k" * 64)


def test_issuer_alone_turns_the_oauth_server_on(issuer_env: None) -> None:
    assert platform_mode()
    assert http.enabled()
    http.validate_env()


@pytest.mark.parametrize(
    ("key", "value", "problem"),
    [
        ("COGNITO_USER_POOL_ID", "eu-west-1_pool", "both set"),
        ("OIDC_ISSUER_URL", "http://broker.example.test", "https origin"),
        ("OIDC_CLIENT_SECRET", "s" * 32, "public client"),
        ("MCP_JWT_SIGNING_KEY", "", "MCP_JWT_SIGNING_KEY is required"),
    ],
)
def test_issuer_env_refusals(
    issuer_env: None, monkeypatch: pytest.MonkeyPatch, key: str, value: str, problem: str
) -> None:
    monkeypatch.setenv(key, value)
    assert any(problem in p for p in issuer_env_problems())
    with pytest.raises(ValueError, match="OIDC issuer"):
        http.validate_env()


def test_issuer_mode_does_not_need_the_cognito_variables(issuer_env: None, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MCP_BASE_URL")
    with pytest.raises(ValueError, match="MCP_BASE_URL"):
        http.validate_env()


def test_issuer_mode_keeps_the_header_routes_internal_base(issuer_env: None, monkeypatch: pytest.MonkeyPatch) -> None:
    from plane_mcp.moneta.header import header_base_url

    monkeypatch.setenv("PLANE_HEADER_INTERNAL_BASE_URL", "http://plane-api:8000")
    assert header_base_url() == "http://plane-api:8000"


@pytest.fixture
def discovered(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    seen: list[str] = []

    def fake(self, config_url, *args):
        seen.append(str(config_url))
        return OIDCConfiguration(
            strict=False,
            issuer=ISSUER,
            authorization_endpoint=f"{ISSUER}/authorize",
            token_endpoint=f"{ISSUER}/token",
            jwks_uri=f"{ISSUER}/.well-known/jwks.json",
        )

    monkeypatch.setattr(OIDCProxy, "get_oidc_configuration", fake)
    return seen


def _provider() -> PlaneIssuerProvider:
    return PlaneIssuerProvider(
        issuer=ISSUER + "/",
        client_id=CLIENT,
        base_url="https://plane-mcp.example.test",
        client_storage=MemoryStore(),
        jwt_signing_key="k" * 64,
    )


def test_provider_discovers_from_the_issuer_and_redeems_as_a_public_client(discovered: list[str]) -> None:
    provider = _provider()
    assert discovered == [f"{ISSUER}/.well-known/openid-configuration"]
    assert provider._upstream_authorization_endpoint == f"{ISSUER}/authorize"
    assert provider._upstream_token_endpoint == f"{ISSUER}/token"
    client = provider._create_upstream_oauth_client()
    assert client.client_id == CLIENT
    assert client.client_secret is None
    assert client.token_endpoint_auth_method == "none"
    verifier = provider._token_validator
    assert isinstance(verifier, IssuerTokenVerifier)
    assert verifier.audience == CLIENT
    assert verifier.issuer == ISSUER


def test_get_cognito_http_mcp_builds_the_issuer_provider(issuer_env: None, monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict = {}

    class _Stop(Exception):
        pass

    def fake(**kwargs):
        captured.update(kwargs)
        raise _Stop

    monkeypatch.setattr(http, "PlaneIssuerProvider", fake)
    monkeypatch.setattr(http, "PlaneCognitoProvider", lambda **_: pytest.fail("Cognito provider built"))
    monkeypatch.setattr(http, "build_oauth_storage", lambda: None)
    with pytest.raises(_Stop):
        http.get_cognito_http_mcp()
    assert captured["issuer"] == ISSUER
    assert captured["client_id"] == CLIENT
    assert captured["redirect_path"] == "/auth/callback"
    assert captured["fallback_refresh_token_expiry_seconds"] == http._REFRESH_TOKEN_FALLBACK_SECONDS


KEYS = RSAKeyPair.generate()


def _verifier() -> IssuerTokenVerifier:
    return IssuerTokenVerifier(
        issuer=ISSUER, client_id=CLIENT, public_key=KEYS.public_key, algorithm="RS256", required_scopes=["openid"]
    )


def _token(**overrides) -> str:
    claims = {"token_use": "access", "email": "ada@example.test", "cognito:username": "ada"}
    audience = overrides.pop("audience", CLIENT)
    issuer = overrides.pop("issuer", ISSUER)
    claims.update(overrides)
    return KEYS.create_token(subject="sub-1", issuer=issuer, audience=audience, additional_claims=claims)


@pytest.mark.anyio
async def test_verifier_accepts_the_issuers_access_token_in_the_cognito_shape() -> None:
    verified = await _verifier().verify_token(_token())
    assert verified is not None
    assert verified.scopes == ["openid"]
    assert verified.claims == {"sub": "sub-1", "username": "ada", "cognito:groups": []}


@pytest.mark.parametrize(
    "overrides",
    [
        {"audience": "fd-00000000-0000-4000-8000-000000000002"},
        {"issuer": "https://other.example.test"},
        {"token_use": "id"},
        {"token_use": None},
    ],
)
@pytest.mark.anyio
async def test_verifier_refuses_another_audience_issuer_or_an_id_token(overrides: dict) -> None:
    assert await _verifier().verify_token(_token(**overrides)) is None
