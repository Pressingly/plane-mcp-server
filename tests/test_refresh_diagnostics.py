"""FOSS-870: every rejected bearer and refresh token is logged with its reason.

askii evidence: a successful rotation, a 401 burst ~25s later, then minutes to
hours later ``Refresh token not found`` for a refresh token whose signature and
expiry still verified. This drives the real FastMCP issuance and rotation on a
fake wall clock from sign-in onwards and checks what each rejection logs: the
reason, the ``jti`` prefix and token hash that join it to its issuance, and never
an email or a token value.
"""

from __future__ import annotations

import logging
import os
import time

import jwt
import pytest
from fastmcp.server.auth.auth import AccessToken
from fastmcp.server.auth.jwt_issuer import JWTIssuer
from fastmcp.server.auth.oauth_proxy.models import ClientCode
from mcp.server.auth.provider import AuthorizationCode

from plane_mcp.moneta import bearer, cognito, session_log
from plane_mcp.moneta.refresh import RecentRefreshes
from tests import test_refresh_resilience as resilience
from tests.test_refresh_resilience import (
    CLAUDE_CALLBACK,
    Session,
    _cognito_tokens,
    _fields,
    _jwt,
    _lines,
    _run,
)

upstream = resilience.upstream

HOUR = 3600
SIGNED_IN_AT = 1_790_000_000.0
FAILURE_ROTATION_AGE = 94 * HOUR + 16 * 60
EMAIL = "user@example.test"


class Clock:
    def __init__(self, now: float) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture
def clock(monkeypatch) -> Clock:
    fake = Clock(SIGNED_IN_AT)
    monkeypatch.setattr(time, "time", fake)
    return fake


@pytest.fixture
def session_log_lines(caplog, monkeypatch):
    monkeypatch.setattr(logging.getLogger("fastmcp"), "propagate", True)
    caplog.set_level(logging.INFO, logger=cognito.logger.name)
    return caplog


class CognitoAtClock:
    """Accepts an upstream access token until its ``exp`` on the fake clock, like JWKS validation would."""

    async def verify_token(self, token: str) -> AccessToken | None:
        claims = _claims_unverified(token)
        if claims.get("exp", 0) <= time.time():
            return None
        return AccessToken(token=token, client_id="cognito-app-client", scopes=["openid"], expires_at=claims["exp"])


async def _sign_in(session: Session) -> dict:
    """The real authorization-code exchange at :data:`SIGNED_IN_AT`, as the mPass bridge leaves it."""
    provider = session.provider
    provider._token_validator = CognitoAtClock()
    provider._recent_refreshes = RecentRefreshes(window_seconds=0)
    idp_tokens = {**_cognito_tokens(), "refresh_token": "cognito-refresh-token"}
    await provider._code_store.put(
        key="code-1",
        value=ClientCode(
            code="code-1",
            client_id=session.client_id,
            redirect_uri=CLAUDE_CALLBACK,
            code_challenge=None,
            code_challenge_method="S256",
            scopes=["openid"],
            idp_tokens=idp_tokens,
            expires_at=time.time() + 300,
            created_at=time.time(),
        ),
        ttl=300,
    )
    client = await provider.get_client(session.client_id)
    code = AuthorizationCode(
        code="code-1",
        scopes=["openid"],
        expires_at=time.time() + 300,
        client_id=session.client_id,
        code_challenge="unused",
        redirect_uri=CLAUDE_CALLBACK,
        redirect_uri_provided_explicitly=True,
    )
    tokens = await provider.exchange_authorization_code(client, code)
    return tokens.model_dump()


async def _rotate_at_failure_age(session: Session, clock: Clock) -> tuple[dict, dict]:
    """Sign in, let ~94h pass, rotate: returns the (signed-in, rotated) token pairs."""
    signed_in = await _sign_in(session)
    clock.advance(FAILURE_ROTATION_AGE)
    response = await session.refresh(signed_in["refresh_token"])
    assert response.status_code == 200, response.text
    return signed_in, response.json()


def _records(caplog, prefix: str) -> list[logging.LogRecord]:
    provider_records = (r for r in caplog.records if r.name == cognito.logger.name)
    return [record for record in provider_records if record.getMessage().startswith(prefix)]


def _claims_unverified(token: str) -> dict:
    return jwt.decode(token, options={"verify_signature": False})


def _token_values(tokens: dict) -> list[str]:
    return [tokens["access_token"], tokens["refresh_token"]]


def _assert_no_secrets(caplog, *tokens: str) -> None:
    text = caplog.text
    assert EMAIL not in text
    assert _cognito_tokens()["id_token"] not in text
    for token in tokens:
        assert token not in text


def test_our_token_hash_matches_fastmcps_refresh_store_key():
    from fastmcp.server.auth.oauth_proxy.models import _hash_token

    token = "a.refresh.token"
    assert session_log.fingerprint(token) == _hash_token(token)[:8]


def _issuer(**overrides: str) -> JWTIssuer:
    return JWTIssuer(**{"issuer": "https://a", "audience": "https://a", "signing_key": b"k" * 32, **overrides})


@pytest.mark.parametrize(
    ("signed_by", "reason"),
    [
        ({"issuer": "https://other"}, "wrong_issuer"),
        ({"audience": "https://other"}, "wrong_audience"),
    ],
)
def test_a_correctly_signed_token_for_another_issuer_or_audience_is_named(signed_by, reason):
    token = _issuer(**signed_by).issue_access_token(client_id="c", scopes=[], jti="other-jti", expires_in=60)

    verdict = bearer.classify(_issuer(), token, time.time())

    assert verdict.reason == reason
    assert verdict.fields()["access_jti"] == "other-jt"


def test_a_correctly_signed_expired_token_is_named_expired():
    issuer = JWTIssuer(issuer="https://a", audience="https://a", signing_key=b"k" * 32)
    token = issuer.issue_access_token(client_id="c", scopes=[], jti="expired-jti", expires_in=-10)

    verdict = bearer.classify(issuer, token, time.time())

    assert verdict.reason == "expired"
    assert verdict.fields()["access_jti"] == "expired-"


def test_an_expired_token_signed_with_another_key_never_has_its_claims_read():
    issuer = JWTIssuer(issuer="https://a", audience="https://a", signing_key=b"k" * 32)
    other = JWTIssuer(issuer="https://a", audience="https://a", signing_key=b"z" * 32)
    token = other.issue_access_token(client_id="c", scopes=[], jti="forged-jti", expires_in=-10)

    verdict = bearer.classify(issuer, token, time.time())

    assert verdict.reason == "bad_signature_or_malformed"
    assert verdict.claims == {}


def test_25s_after_rotation_the_new_access_token_works_and_the_old_one_is_named_expired(
    upstream, clock, session_log_lines
):
    async def scenario(session: Session):
        previous, rotated = await _rotate_at_failure_age(session, clock)
        old_access = previous["access_token"]
        clock.advance(25)

        assert await session.provider.load_access_token(rotated["access_token"]) is not None
        assert await session.provider.load_access_token(old_access) is None

        [line] = _lines(session_log_lines, f"{cognito.SESSION_BEARER_REJECTED}: ")
        fields = _fields(line)
        assert fields["reason"] == "expired"
        assert fields["access_jti"] == _claims_unverified(old_access)["jti"][:8]
        assert fields["since_exp"].endswith("s") and int(fields["since_exp"][:-1]) > 90 * HOUR
        _assert_no_secrets(session_log_lines, old_access, rotated["access_token"])

    _run(scenario)


def test_rotation_and_issuance_log_the_ids_later_rejections_carry(upstream, clock, session_log_lines):
    async def scenario(session: Session):
        previous, rotated = await _rotate_at_failure_age(session, clock)

        [issued] = _lines(session_log_lines, f"{cognito.SESSION_ISSUED}: ")
        [rotation] = _lines(session_log_lines, f"{cognito.SESSION_ROTATED}: ")
        assert _fields(issued)["refresh"] == session_log.fingerprint(previous["refresh_token"])
        assert _fields(rotation)["predecessor"] == session_log.fingerprint(previous["refresh_token"])
        assert _fields(rotation)["refresh"] == session_log.fingerprint(rotated["refresh_token"])
        assert _fields(rotation)["access_jti"] == _claims_unverified(rotated["access_token"])["jti"][:8]
        assert _fields(rotation)["username"] == "mpass-1"
        assert "exchange_ms" in _fields(rotation)
        _assert_no_secrets(session_log_lines, *_token_values(previous), *_token_values(rotated))

    _run(scenario)


def test_a_rotated_predecessor_presented_late_is_refused_and_joins_its_rotation_line(
    upstream, clock, session_log_lines
):
    async def scenario(session: Session):
        previous, _ = await _rotate_at_failure_age(session, clock)
        clock.advance(2 * HOUR)

        late = await session.refresh(previous["refresh_token"])

        assert late.json()["error"] == "invalid_grant"
        [rotation] = _lines(session_log_lines, f"{cognito.SESSION_ROTATED}: ")
        [unknown] = _lines(session_log_lines, f"{cognito.SESSION_REFRESH_TOKEN_UNKNOWN}: ")
        assert _fields(unknown)["token_hash"] == _fields(rotation)["predecessor"]
        assert _fields(unknown)["reason"] == "not_stored"
        assert _fields(unknown)["username"] == "mpass-1"
        assert "redeem" not in session_log_lines.text
        _assert_no_secrets(session_log_lines, previous["refresh_token"])

    _run(scenario)


def test_a_signed_refresh_token_never_stored_is_reported_not_stored(upstream, clock, session_log_lines):
    async def scenario(session: Session):
        stray = session.provider.jwt_issuer.issue_refresh_token(
            client_id=session.client_id, scopes=["openid"], jti="never-stored", expires_in=HOUR
        )

        assert (await session.refresh(stray)).json()["error"] == "invalid_grant"

        [unknown] = _lines(session_log_lines, f"{cognito.SESSION_REFRESH_TOKEN_UNKNOWN}: ")
        assert _fields(unknown)["reason"] == "not_stored"
        assert _fields(unknown)["refresh_jti"] == "never-st"
        assert _fields(unknown)["token_hash"] == session_log.fingerprint(stray)

    _run(scenario)


def test_a_forged_refresh_token_is_reported_without_its_claims(upstream, clock, session_log_lines):
    async def scenario(session: Session):
        forged = _jwt({"jti": "forged", "token_use": "refresh", "client_id": session.client_id})

        assert (await session.refresh(forged)).json()["error"] == "invalid_grant"

        [unknown] = _lines(session_log_lines, f"{cognito.SESSION_REFRESH_TOKEN_UNKNOWN}: ")
        assert _fields(unknown)["reason"] == "bad_signature_or_malformed"
        assert _fields(unknown)["refresh_jti"] == "-"

    _run(scenario)


@pytest.mark.parametrize(
    ("bearer_kind", "reason"),
    [
        ("not-a-token", "bad_signature_or_malformed"),
        ("...", "bad_signature_or_malformed"),
        ("a.b", "bad_signature_or_malformed"),
        ("foreign", "bad_signature_or_malformed"),
    ],
)
def test_every_bearer_rejection_names_its_reason(upstream, clock, session_log_lines, bearer_kind, reason):
    async def scenario(session: Session):
        await _sign_in(session)
        tokens = {"foreign": _jwt({"jti": "x", "exp": time.time() + 60})}
        token = tokens.get(bearer_kind, bearer_kind)

        assert await session.provider.load_access_token(token) is None

        [line] = _lines(session_log_lines, f"{cognito.SESSION_BEARER_REJECTED}: ")
        assert _fields(line)["reason"] == reason
        _assert_no_secrets(session_log_lines, token)

    _run(scenario)


def test_the_revocation_probe_of_a_refresh_token_is_logged_only_at_debug(upstream, clock, session_log_lines):
    async def scenario(session: Session):
        signed_in = await _sign_in(session)
        session_log_lines.set_level(logging.DEBUG, logger=cognito.logger.name)

        assert await session.provider.load_access_token(signed_in["refresh_token"]) is None

        [record] = _records(session_log_lines, f"{cognito.SESSION_BEARER_REJECTED}: ")
        assert record.levelno == logging.DEBUG
        assert _fields(record.getMessage())["reason"] == "wrong_token_use"
        _assert_no_secrets(session_log_lines, signed_in["refresh_token"])

    _run(scenario)


def test_a_classifier_failure_still_answers_401_as_unclassified(upstream, clock, session_log_lines, monkeypatch):
    def broken(*_args, **_kwargs):
        raise RuntimeError("classifier bug")

    monkeypatch.setattr(cognito, "classify", broken)

    async def scenario(session: Session):
        assert await session.provider.load_access_token("not-a-token") is None

        [line] = _lines(session_log_lines, f"{cognito.SESSION_BEARER_REJECTED}: ")
        assert _fields(line)["reason"] == "unclassified"
        [note] = _lines(session_log_lines, "MCP session token not classified: ")
        assert "error=RuntimeError" in note

    _run(scenario)


def test_a_verified_bearer_without_a_jti_mapping_is_named_jti_unknown(upstream, clock, session_log_lines):
    async def scenario(session: Session):
        signed_in = await _sign_in(session)
        jti = _claims_unverified(signed_in["access_token"])["jti"]
        await session.provider._jti_mapping_store.delete(key=jti)

        assert await session.provider.load_access_token(signed_in["access_token"]) is None

        [line] = _lines(session_log_lines, f"{cognito.SESSION_REJECTED}: ")
        assert _fields(line)["reason"] == "jti_unknown"
        assert _fields(line)["access_jti"] == jti[:8]
        _assert_no_secrets(session_log_lines, signed_in["access_token"])

    _run(scenario)


def test_a_revoked_refresh_token_is_logged_at_info_once_revoked(upstream, clock, session_log_lines):
    async def scenario(session: Session):
        signed_in = await _sign_in(session)
        client = await session.provider.get_client(session.client_id)
        loaded = await session.provider.load_refresh_token(client, signed_in["refresh_token"])

        await session.provider.revoke_token(loaded)

        assert await session.provider.load_refresh_token(client, signed_in["refresh_token"]) is None
        [record] = _records(session_log_lines, f"{cognito.SESSION_REVOKED}: ")
        assert record.levelno == logging.INFO
        assert _fields(record.getMessage())["token_use"] == "refresh"
        assert _fields(record.getMessage())["token_hash"] == session_log.fingerprint(signed_in["refresh_token"])
        _assert_no_secrets(session_log_lines, signed_in["refresh_token"])

    _run(scenario)


def test_a_revoked_access_token_carries_no_hash_of_the_upstream_token(upstream, clock, session_log_lines):
    async def scenario(session: Session):
        signed_in = await _sign_in(session)
        loaded = await session.provider.load_access_token(signed_in["access_token"])

        await session.provider.revoke_token(loaded)

        [line] = _lines(session_log_lines, f"{cognito.SESSION_REVOKED}: ")
        assert loaded.client_id == os.environ["OIDC_CLIENT_ID"]
        assert _fields(line) == {"token_use": "access", "client_id": session_log.UPSTREAM_CLIENT_LABEL}

    _run(scenario)


def test_a_failed_revocation_is_logged_as_failed_and_reraised(upstream, clock, session_log_lines, monkeypatch):
    class StoreDown(Exception):
        pass

    async def refuse(*_args, **_kwargs):
        raise StoreDown

    async def scenario(session: Session):
        signed_in = await _sign_in(session)
        client = await session.provider.get_client(session.client_id)
        loaded = await session.provider.load_refresh_token(client, signed_in["refresh_token"])
        monkeypatch.setattr(session.provider._refresh_token_store, "delete", refuse)

        with pytest.raises(StoreDown):
            await session.provider.revoke_token(loaded)

        assert _lines(session_log_lines, f"{cognito.SESSION_REVOKED}: ") == []
        [line] = _lines(session_log_lines, f"{cognito.SESSION_REVOKE_FAILED}: ")
        assert _fields(line)["error"] == "StoreDown"
        assert _fields(line)["token_hash"] == session_log.fingerprint(signed_in["refresh_token"])

    _run(scenario)
