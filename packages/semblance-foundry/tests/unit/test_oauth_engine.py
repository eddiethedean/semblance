"""Exercise OAuth state directly with a controlled clock."""

from base64 import urlsafe_b64encode
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from hashlib import sha256
from threading import Barrier

import pytest

from semblance_foundry._oauth_engine import (
    ClientRegistration,
    OAuthEngine,
    OAuthError,
    OAuthPolicy,
    TokenSet,
)

_REDIRECT = "http://localhost:8000/callback"
_PUBLIC = ClientRegistration("browser", redirect_uris=(_REDIRECT,))
_SCOPES = ("records:read", "records:write")
_SERVICE = ClientRegistration("service", "local-secret", scopes=_SCOPES)
_VERIFIER = "v" * 43
_CHALLENGE = (
    urlsafe_b64encode(sha256(_VERIFIER.encode()).digest()).rstrip(b"=").decode()
)


@dataclass
class _Clock:
    now: float = 0.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock() -> _Clock:
    return _Clock()


@pytest.fixture
def engine(clock: _Clock) -> OAuthEngine:
    return OAuthEngine(
        (_PUBLIC, _SERVICE),
        OAuthPolicy(
            access_token_ttl=10, code_ttl=20, refresh_idle_ttl=100, refresh_grace=5
        ),
        clock=clock,
    )


def _code(engine: OAuthEngine, *, allow_refresh: bool = True) -> str:
    request = engine.prepare_authorization(
        client_id=_PUBLIC.client_id,
        redirect_uri=_REDIRECT,
        response_type="code",
        challenge=_CHALLENGE,
        challenge_method="S256",
    )
    return engine.issue_code(request, _SCOPES, allow_refresh=allow_refresh)


def _exchange(engine: OAuthEngine, code: str, *, verifier: str = _VERIFIER) -> TokenSet:
    return engine.exchange_code(
        _PUBLIC, code=code, verifier=verifier, redirect_uri=_REDIRECT, scopes=None
    )


def test_authenticates_clients_without_http(engine: OAuthEngine) -> None:
    service = engine.authenticate("service", "local-secret")
    assert service is _SERVICE
    assert engine.authenticate("browser", None) is _PUBLIC
    for client_id, secret in (("service", None), ("service", "wrong"), ("browser", "")):
        with pytest.raises(OAuthError, match="invalid_client"):
            engine.authenticate(client_id, secret)
    with pytest.raises(OAuthError, match="unauthorized_client"):
        engine.issue_client_credentials(_PUBLIC, _SCOPES)
    with pytest.raises(OAuthError, match="invalid_scope"):
        engine.issue_client_credentials(service, ("other:read",))

    tokens = engine.issue_client_credentials(service, _SCOPES)
    assert tokens.scopes == _SCOPES
    assert tokens.expires_in == 10
    assert tokens.refresh_token is None
    assert engine.accepts(tokens.access_token)


def test_pkce_code_expiry_and_single_use(engine: OAuthEngine, clock: _Clock) -> None:
    expired = _code(engine)
    clock.now = 20
    with pytest.raises(OAuthError, match="invalid_grant"):
        _exchange(engine, expired)

    code = _code(engine, allow_refresh=False)
    with pytest.raises(OAuthError, match="invalid_grant"):
        _exchange(engine, code, verifier="z" * 43)
    tokens = _exchange(engine, code)
    assert tokens.refresh_token is None
    with pytest.raises(OAuthError, match="invalid_grant"):
        _exchange(engine, code)


def test_expired_access_still_revokes_grant(engine: OAuthEngine, clock: _Clock) -> None:
    original = _exchange(engine, _code(engine))
    assert original.refresh_token is not None
    clock.now = 5
    rotated = engine.refresh(_PUBLIC, original.refresh_token)
    assert rotated.refresh_token is not None
    clock.now = 10
    assert not engine.accepts(original.access_token)
    assert engine.accepts(rotated.access_token)

    engine.revoke(_PUBLIC, original.access_token)
    assert not engine.accepts(rotated.access_token)
    with pytest.raises(OAuthError, match="invalid_grant"):
        engine.refresh(_PUBLIC, rotated.refresh_token)


def test_reuse_at_grace_boundary_revokes_all_tokens(
    engine: OAuthEngine, clock: _Clock
) -> None:
    original = _exchange(engine, _code(engine))
    assert original.refresh_token is not None
    narrowed = engine.refresh(_PUBLIC, original.refresh_token, (_SCOPES[0],))
    assert narrowed.scopes == (_SCOPES[0],)
    assert narrowed.refresh_token is not None
    clock.now = 4
    retry = engine.refresh(_PUBLIC, original.refresh_token, (_SCOPES[0],))
    assert retry.refresh_token == narrowed.refresh_token
    assert retry.access_token == narrowed.access_token

    clock.now = 5
    with pytest.raises(OAuthError, match="invalid_grant"):
        engine.refresh(_PUBLIC, original.refresh_token)
    assert not engine.accepts(original.access_token)
    assert not engine.accepts(narrowed.access_token)
    with pytest.raises(OAuthError, match="invalid_grant"):
        engine.refresh(_PUBLIC, narrowed.refresh_token)


def test_concurrent_refresh_creates_one_successor(engine: OAuthEngine) -> None:
    original = _exchange(engine, _code(engine))
    refresh_token = original.refresh_token
    assert refresh_token is not None
    start = Barrier(2)

    def refresh() -> TokenSet:
        start.wait(timeout=5)
        return engine.refresh(_PUBLIC, refresh_token)

    with ThreadPoolExecutor(max_workers=2) as workers:
        first = workers.submit(refresh)
        second = workers.submit(refresh)
        rotated = first.result(timeout=5)
        assert second.result(timeout=5) == rotated
    assert rotated.refresh_token != refresh_token
    assert rotated.access_token != original.access_token


def test_refresh_idle_timeout_is_configurable(
    engine: OAuthEngine, clock: _Clock
) -> None:
    original = _exchange(engine, _code(engine))
    assert original.refresh_token is not None
    clock.now = 99
    rotated = engine.refresh(_PUBLIC, original.refresh_token)
    assert rotated.refresh_token is not None
    clock.now = 199
    with pytest.raises(OAuthError, match="invalid_grant"):
        engine.refresh(_PUBLIC, rotated.refresh_token)
