"""Exercise OAuth state directly with a controlled clock."""

from base64 import urlsafe_b64encode
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from hashlib import sha256
from threading import Barrier
from typing import cast

import pytest

from semblance.oauth import (
    AuthenticatedClient,
    AuthorizationRequest,
    ClientRegistration,
    OAuthEngine,
    OAuthError,
    OAuthPolicy,
    TokenSet,
)

_REDIRECT = "http://localhost:8000/callback"
_SCOPES = ("records:read", "records:write")
_PUBLIC = ClientRegistration("browser", redirect_uris=(_REDIRECT,), scopes=_SCOPES)
_SERVICE = ClientRegistration("service", "local-secret", scopes=_SCOPES)
_POLICY = OAuthPolicy(
    access_token_ttl=10, code_ttl=20, refresh_idle_ttl=100, refresh_grace=5
)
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
    return OAuthEngine((_PUBLIC, _SERVICE), _POLICY, clock=clock)


@pytest.mark.parametrize(
    "setting",
    [
        {"access_token_ttl": 0},
        {"code_ttl": -1},
        {"refresh_idle_ttl": 0},
        {"refresh_grace": -1},
        {"refresh_scope": "two scopes"},
        {"rotate_refresh_tokens": 1},
        {"refresh_absolute_ttl": 99},
        {"refresh_absolute_ttl": 100, "rotate_refresh_tokens": False},
    ],
)
def test_rejects_invalid_oauth_policies(setting: dict[str, int | str]) -> None:
    with pytest.raises(ValueError):
        replace(_POLICY, **setting)


@pytest.mark.parametrize(
    "setting",
    [
        {"grant_types": ()},
        {"grant_types": ("client_credentials", "client_credentials")},
        {"grant_types": ("password",)},
        {"grant_types": ("refresh_token",)},
        {"client_authentication_methods": ()},
        {
            "client_authentication_methods": (
                "client_secret_basic",
                "client_secret_basic",
            )
        },
        {"client_authentication_methods": ("client_secret_jwt",)},
    ],
)
def test_rejects_invalid_oauth_capability_configuration(
    setting: dict[str, object],
) -> None:
    with pytest.raises(ValueError):
        replace(_POLICY, **setting)


def test_rejects_duplicate_clients_and_invalid_redirects() -> None:
    with pytest.raises(ValueError, match="unique"):
        OAuthEngine((_PUBLIC, _PUBLIC), _POLICY)
    with pytest.raises(ValueError, match="absolute HTTP"):
        ClientRegistration("browser", redirect_uris=("/callback",))


def test_client_grant_configuration_is_validated() -> None:
    with pytest.raises(ValueError, match="redirect URI"):
        ClientRegistration("browser", grant_types=("authorization_code",))
    with pytest.raises(ValueError, match="confidential client"):
        ClientRegistration("public", grant_types=("client_credentials",))
    with pytest.raises(ValueError, match="confidential client"):
        ClientRegistration(
            "disabled-service",
            "secret",
            allow_client_credentials=False,
            grant_types=("client_credentials",),
        )
    with pytest.raises(
        ValueError, match="require authorization-code or device-code grants"
    ):
        ClientRegistration(
            "browser",
            redirect_uris=(_REDIRECT,),
            grant_types=("refresh_token",),
        )


def test_client_auth_methods_distinguish_public_and_confidential_clients() -> None:
    engine = OAuthEngine((_PUBLIC, _SERVICE), _POLICY)

    assert engine.client_authentication_methods_for(_PUBLIC.client_id) == ("none",)
    assert engine.client_authentication_methods_for(_SERVICE.client_id) == (
        "client_secret_basic",
        "client_secret_post",
    )
    assert engine.authenticate(_PUBLIC.client_id, None, method="none")
    assert engine.authenticate(
        _SERVICE.client_id, "local-secret", method="client_secret_post"
    )
    basic_only = replace(
        _SERVICE, client_authentication_methods=("client_secret_basic",)
    )
    restricted = OAuthEngine((basic_only,), _POLICY)
    assert restricted.client_authentication_methods_for(basic_only.client_id) == (
        "client_secret_basic",
    )
    with pytest.raises(OAuthError, match="invalid_client"):
        restricted.authenticate(
            basic_only.client_id,
            "local-secret",
            method="client_secret_post",
        )
    for client_id, secret, method in (
        (_PUBLIC.client_id, None, "client_secret_basic"),
        (_SERVICE.client_id, "local-secret", "none"),
    ):
        with pytest.raises(OAuthError, match="invalid_client"):
            engine.authenticate(client_id, secret, method=method)


def test_engine_enforces_issuer_and_client_grant_allow_lists() -> None:
    policy = replace(_POLICY, grant_types=("client_credentials",))
    service = replace(_SERVICE, grant_types=("client_credentials",))
    engine = OAuthEngine((service, _PUBLIC), policy)

    assert engine.grant_types == ("client_credentials",)
    assert engine.grant_types_for_client(service.client_id) == ("client_credentials",)
    assert engine.grant_types_for_client(_PUBLIC.client_id) == ()
    with pytest.raises(OAuthError, match="unsupported_response_type"):
        _prepare(engine)
    service_handle = engine.authenticate(service.client_id, service.client_secret)
    token = engine.issue_client_credentials(service_handle, _SCOPES)
    assert engine.accepts(token.access_token)

    disabled_service = replace(_SERVICE, grant_types=())
    disabled_engine = OAuthEngine((disabled_service,), policy)
    with pytest.raises(OAuthError, match="unauthorized_client"):
        disabled_engine.issue_client_credentials(
            disabled_engine.authenticate(
                disabled_service.client_id, disabled_service.client_secret
            ),
            _SCOPES,
        )


def test_client_can_disable_refresh_without_disabling_authorization_code() -> None:
    policy = replace(_POLICY, grant_types=("authorization_code",))
    browser = replace(_PUBLIC, grant_types=("authorization_code",))
    engine = OAuthEngine((browser,), policy)
    request = _prepare(engine)

    assert request.allow_refresh is False
    tokens = _exchange(engine, engine.issue_code(request))
    assert tokens.refresh_token is None


def test_issuer_authentication_methods_are_enforced_by_engine() -> None:
    policy = replace(_POLICY, client_authentication_methods=("client_secret_basic",))
    engine = OAuthEngine((_SERVICE,), policy)

    assert engine.client_authentication_methods == ("client_secret_basic",)
    assert engine.authenticate(_SERVICE.client_id, "local-secret")
    assert engine.authenticate(
        _SERVICE.client_id, "local-secret", method="client_secret_basic"
    )
    with pytest.raises(OAuthError, match="invalid_client"):
        engine.authenticate(
            _SERVICE.client_id, "local-secret", method="client_secret_post"
        )

    form_only = replace(_SERVICE, client_authentication_methods=("client_secret_post",))
    with pytest.raises(ValueError, match="supported by the issuer"):
        OAuthEngine((form_only,), policy)

    public_without_auth_method = replace(
        _POLICY, client_authentication_methods=("client_secret_basic",)
    )
    with pytest.raises(ValueError, match="compatible authentication method"):
        OAuthEngine((_PUBLIC,), public_without_auth_method)


def test_callback_must_be_explicit_when_multiple_are_registered() -> None:
    second_redirect = "http://localhost:8001/callback"
    client = ClientRegistration(
        "browser", redirect_uris=(_REDIRECT, second_redirect), scopes=_SCOPES
    )
    engine = OAuthEngine((client,), _POLICY)

    assert (
        engine.authorization_redirect(client_id="browser", redirect_uri=_REDIRECT)
        == _REDIRECT
    )
    assert (
        engine.authorization_redirect(client_id="browser", redirect_uri=second_redirect)
        == second_redirect
    )
    with pytest.raises(OAuthError, match="invalid_request"):
        engine.authorization_redirect(client_id="browser", redirect_uri=None)


@pytest.mark.parametrize("redirect_uris", [(_REDIRECT,), (_REDIRECT, _REDIRECT)])
def test_omitted_callback_uses_the_only_distinct_registered_uri(
    redirect_uris: tuple[str, ...],
) -> None:
    client = replace(_PUBLIC, redirect_uris=redirect_uris)
    engine = OAuthEngine((client,), _POLICY)

    assert (
        engine.authorization_redirect(client_id=client.client_id, redirect_uri=None)
        == _REDIRECT
    )


def test_client_credentials_can_be_disabled_for_confidential_browser_client() -> None:
    browser = ClientRegistration(
        "confidential-browser",
        "browser-secret",
        redirect_uris=(_REDIRECT,),
        scopes=_SCOPES,
        allow_client_credentials=False,
    )
    engine = OAuthEngine((browser,), _POLICY)

    with pytest.raises(OAuthError, match="unauthorized_client"):
        engine.issue_client_credentials(
            engine.authenticate(browser.client_id, "browser-secret"), _SCOPES
        )


def test_accepts_can_require_access_token_scopes(engine: OAuthEngine) -> None:
    code = _code(engine)
    tokens = _exchange(engine, code)

    assert engine.accepts(tokens.access_token)
    assert engine.accepts(tokens.access_token, ("records:read",))
    assert not engine.accepts(tokens.access_token, ("offline_access",))


@pytest.fixture
def browser(engine: OAuthEngine) -> AuthenticatedClient:
    return engine.authenticate(_PUBLIC.client_id, None)


def _prepare(
    engine: OAuthEngine,
    *,
    requested_scopes: tuple[str, ...] = _SCOPES,
    allow_refresh: bool = True,
) -> AuthorizationRequest:
    return engine.prepare_authorization(
        client_id=_PUBLIC.client_id,
        redirect_uri=_REDIRECT,
        response_type="code",
        challenge=_CHALLENGE,
        challenge_method="S256",
        requested_scopes=requested_scopes,
        allow_refresh=allow_refresh,
    )


def _code(engine: OAuthEngine, *, allow_refresh: bool = True) -> str:
    return engine.issue_code(_prepare(engine, allow_refresh=allow_refresh))


def _exchange(engine: OAuthEngine, code: str, *, verifier: str = _VERIFIER) -> TokenSet:
    return engine.exchange_code(
        engine.authenticate(_PUBLIC.client_id, None),
        code=code,
        verifier=verifier,
        redirect_uri=_REDIRECT,
        scopes=None,
    )


def test_authenticates_clients_without_http(
    engine: OAuthEngine, browser: AuthenticatedClient
) -> None:
    service = engine.authenticate("service", "local-secret")
    assert service is not browser
    for client_id, secret in (("service", None), ("service", "wrong"), ("browser", "")):
        with pytest.raises(OAuthError, match="invalid_client"):
            engine.authenticate(client_id, secret)
    with pytest.raises(OAuthError, match="unauthorized_client"):
        engine.issue_client_credentials(browser, _SCOPES)
    with pytest.raises(OAuthError, match="invalid_scope"):
        engine.issue_client_credentials(service, ("other:read",))
    with pytest.raises(OAuthError, match="invalid_scope"):
        engine.issue_client_credentials(service, ("offline_access",))

    tokens = engine.issue_client_credentials(service, _SCOPES)
    assert tokens.scopes == _SCOPES
    assert tokens.expires_in == 10
    assert tokens.refresh_token is None
    assert engine.accepts(tokens.access_token)


@pytest.mark.parametrize("source", ["registration", "different-engine", "unissued"])
def test_grant_operations_require_an_engine_authenticated_client(
    engine: OAuthEngine, source: str
) -> None:
    if source == "registration":
        service = cast(AuthenticatedClient, _SERVICE)
        browser = cast(AuthenticatedClient, _PUBLIC)
    elif source == "different-engine":
        other = OAuthEngine((_PUBLIC, _SERVICE), _POLICY)
        service = other.authenticate(_SERVICE.client_id, _SERVICE.client_secret)
        browser = other.authenticate(_PUBLIC.client_id, None)
    else:
        service = AuthenticatedClient(_SERVICE.client_id)
        browser = AuthenticatedClient(_PUBLIC.client_id)

    with pytest.raises(OAuthError, match="invalid_client"):
        engine.issue_client_credentials(service, _SCOPES)
    code = _code(engine)
    with pytest.raises(OAuthError, match="invalid_client"):
        engine.exchange_code(
            browser, code=code, verifier=_VERIFIER, redirect_uri=_REDIRECT, scopes=None
        )

    tokens = _exchange(engine, code)
    assert tokens.refresh_token is not None
    with pytest.raises(OAuthError, match="invalid_client"):
        engine.refresh(browser, tokens.refresh_token)
    with pytest.raises(OAuthError, match="invalid_client"):
        engine.revoke(browser, tokens.access_token)
    assert engine.accepts(tokens.access_token)


def test_authorization_preparation_binds_validated_scopes(
    engine: OAuthEngine, browser: AuthenticatedClient
) -> None:
    with pytest.raises(OAuthError, match="invalid_scope"):
        _prepare(engine, requested_scopes=("other:read",))

    read_only = (_SCOPES[0],)
    prepared = _prepare(engine, requested_scopes=read_only)
    other = OAuthEngine((_PUBLIC, _SERVICE), _POLICY)
    for invalid in (_prepare(other), replace(prepared, scopes=_SCOPES)):
        with pytest.raises(OAuthError, match="invalid_request"):
            engine.issue_code(invalid)

    code = engine.issue_code(prepared)
    with pytest.raises(OAuthError, match="invalid_request"):
        engine.issue_code(prepared)
    with pytest.raises(OAuthError, match="invalid_scope"):
        engine.exchange_code(
            browser,
            code=code,
            verifier=_VERIFIER,
            redirect_uri=_REDIRECT,
            scopes=_SCOPES,
        )
    tokens = _exchange(engine, code)
    assert tokens.scopes == read_only
    assert tokens.refresh_token is not None
    with pytest.raises(OAuthError, match="invalid_scope"):
        engine.refresh(browser, tokens.refresh_token, _SCOPES)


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


def test_expired_access_still_revokes_grant(
    engine: OAuthEngine, clock: _Clock, browser: AuthenticatedClient
) -> None:
    original = _exchange(engine, _code(engine))
    assert original.refresh_token is not None
    clock.now = 5
    rotated = engine.refresh(browser, original.refresh_token)
    assert rotated.refresh_token is not None
    clock.now = 10
    assert not engine.accepts(original.access_token)
    assert engine.accepts(rotated.access_token)

    engine.revoke(browser, original.access_token)
    assert not engine.accepts(rotated.access_token)
    with pytest.raises(OAuthError, match="invalid_grant"):
        engine.refresh(browser, rotated.refresh_token)


def test_reuse_at_grace_boundary_revokes_all_tokens(
    engine: OAuthEngine, clock: _Clock, browser: AuthenticatedClient
) -> None:
    original = _exchange(engine, _code(engine))
    assert original.refresh_token is not None
    narrowed = engine.refresh(browser, original.refresh_token, (_SCOPES[0],))
    assert narrowed.scopes == (_SCOPES[0],)
    assert narrowed.refresh_token is not None
    clock.now = 1
    successor = engine.refresh(browser, narrowed.refresh_token, (_SCOPES[0],))
    assert successor.refresh_token is not None
    clock.now = 4
    retry = engine.refresh(browser, original.refresh_token, (_SCOPES[0],))
    assert retry.refresh_token == successor.refresh_token
    assert retry.access_token == successor.access_token

    clock.now = 5
    with pytest.raises(OAuthError, match="invalid_grant"):
        engine.refresh(browser, original.refresh_token)
    assert not engine.accepts(original.access_token)
    assert not engine.accepts(narrowed.access_token)
    assert not engine.accepts(successor.access_token)
    with pytest.raises(OAuthError, match="invalid_grant"):
        engine.refresh(browser, successor.refresh_token)


def test_concurrent_refresh_creates_one_successor(
    engine: OAuthEngine, browser: AuthenticatedClient
) -> None:
    original = _exchange(engine, _code(engine))
    refresh_token = original.refresh_token
    assert refresh_token is not None
    start = Barrier(2)

    def refresh() -> TokenSet:
        start.wait(timeout=5)
        return engine.refresh(browser, refresh_token)

    with ThreadPoolExecutor(max_workers=2) as workers:
        first = workers.submit(refresh)
        second = workers.submit(refresh)
        rotated = first.result(timeout=5)
        assert second.result(timeout=5) == rotated
    assert rotated.refresh_token != refresh_token
    assert rotated.access_token != original.access_token


def test_expiry_cleanup_only_removes_expired_grants(clock: _Clock) -> None:
    engine = OAuthEngine((_PUBLIC,), _POLICY, clock=clock)
    browser = engine.authenticate(_PUBLIC.client_id, None)
    sessions = [_exchange(engine, _code(engine)) for _ in range(4)]
    assert all(session.refresh_token is not None for session in sessions)

    clock.now = 50
    active = engine.refresh(browser, sessions[0].refresh_token or "")
    assert active.refresh_token is not None
    assert len(engine._grant_expirations._grants) == 4

    clock.now = 100
    assert not engine.accepts(sessions[1].access_token)
    with pytest.raises(OAuthError, match="invalid_grant"):
        engine.refresh(browser, sessions[1].refresh_token or "")
    assert len(engine._grant_expirations._grants) == 1
    assert len(engine._grant_expirations._positions) == 1

    for _ in range(25):
        clock.now += 1
        active = engine.refresh(browser, active.refresh_token)
        assert len(engine._grant_expirations._grants) == 1
        assert len(engine._grant_expirations._positions) == 1


def test_revoking_one_grant_discards_only_its_token_history(
    engine: OAuthEngine, browser: AuthenticatedClient
) -> None:
    revoked = _exchange(engine, _code(engine))
    survivor = _exchange(engine, _code(engine))
    assert revoked.refresh_token and survivor.refresh_token

    engine.revoke(browser, revoked.access_token)

    assert len(engine._grant_expirations._grants) == 1
    assert revoked.refresh_token not in engine._refresh_tokens
    assert revoked.access_token not in engine._access_grants
    assert engine.accepts(survivor.access_token)
    next_tokens = engine.refresh(browser, survivor.refresh_token)
    assert next_tokens.refresh_token != survivor.refresh_token


def test_expired_refresh_history_keeps_live_access_revocable(clock: _Clock) -> None:
    policy = replace(_POLICY, access_token_ttl=200)
    engine = OAuthEngine((_PUBLIC,), policy, clock=clock)
    browser = engine.authenticate(_PUBLIC.client_id, None)
    tokens = _exchange(engine, _code(engine))
    assert tokens.refresh_token is not None

    clock.now = 100
    assert engine.accepts(tokens.access_token)
    with pytest.raises(OAuthError, match="invalid_grant"):
        engine.refresh(browser, tokens.refresh_token)
    assert tokens.refresh_token not in engine._refresh_tokens
    assert tokens.access_token not in engine._access_grants
    assert len(engine._grant_expirations._grants) == 1

    engine.revoke(browser, tokens.access_token)

    assert not engine.accepts(tokens.access_token)
    assert not engine._grant_expirations._grants


def test_expired_grant_cleanup_finishes_after_last_access_expires(
    clock: _Clock,
) -> None:
    policy = replace(_POLICY, access_token_ttl=200)
    engine = OAuthEngine((_PUBLIC, _SERVICE), policy, clock=clock)
    service = engine.authenticate(_SERVICE.client_id, _SERVICE.client_secret)
    tokens = _exchange(engine, _code(engine))
    assert tokens.refresh_token is not None

    clock.now = 100
    assert engine.accepts(tokens.access_token)
    assert len(engine._grant_expirations._grants) == 1
    assert tokens.refresh_token in engine._refresh_tokens

    engine.issue_client_credentials(service, _SCOPES)
    assert tokens.refresh_token not in engine._refresh_tokens
    assert len(engine._grant_expirations._grants) == 1

    clock.now = 200
    engine.issue_client_credentials(service, _SCOPES)

    assert tokens.access_token not in engine._tokens
    assert tokens.access_token not in engine._access_grants
    assert not engine._grant_expirations._grants


def test_rotation_does_not_scan_other_grants_token_indexes(
    engine: OAuthEngine, browser: AuthenticatedClient
) -> None:
    rotating = _exchange(engine, _code(engine))
    unrelated = _exchange(engine, _code(engine))
    assert rotating.refresh_token and unrelated.refresh_token

    class NoScanDict(dict):
        def __iter__(self):
            raise AssertionError("rotation traversed a global token index")

        def items(self):
            raise AssertionError("rotation traversed a global token index")

        def values(self):
            raise AssertionError("rotation traversed a global token index")

    engine._refresh_tokens = NoScanDict(engine._refresh_tokens)
    engine._access_grants = NoScanDict(engine._access_grants)

    successor = engine.refresh(browser, rotating.refresh_token)

    assert successor.refresh_token != rotating.refresh_token
    assert engine._refresh_tokens[unrelated.refresh_token].grant is not None


def test_refresh_idle_timeout_is_configurable(
    engine: OAuthEngine, clock: _Clock, browser: AuthenticatedClient
) -> None:
    original = _exchange(engine, _code(engine))
    assert original.refresh_token is not None
    clock.now = 99
    rotated = engine.refresh(browser, original.refresh_token)
    assert rotated.refresh_token is not None
    clock.now = 199
    with pytest.raises(OAuthError, match="invalid_grant"):
        engine.refresh(browser, rotated.refresh_token)


def test_refresh_can_keep_token_without_rotation(
    clock: _Clock, browser: AuthenticatedClient
) -> None:
    policy = replace(_POLICY, rotate_refresh_tokens=False)
    stable_engine = OAuthEngine((_PUBLIC, _SERVICE), policy, clock=clock)
    client = stable_engine.authenticate(_PUBLIC.client_id, None)
    original = _exchange(stable_engine, _code(stable_engine))
    assert original.refresh_token is not None

    clock.now = 10
    refreshed = stable_engine.refresh(client, original.refresh_token)
    assert refreshed.refresh_token == original.refresh_token
    assert refreshed.access_token != original.access_token

    clock.now = 20
    refreshed_again = stable_engine.refresh(client, original.refresh_token)
    assert refreshed_again.refresh_token == original.refresh_token


def test_absolute_session_timeout_caps_rotated_refresh_lifetime(
    clock: _Clock,
) -> None:
    policy = replace(_POLICY, refresh_absolute_ttl=125)
    capped_engine = OAuthEngine((_PUBLIC, _SERVICE), policy, clock=clock)
    client = capped_engine.authenticate(_PUBLIC.client_id, None)
    original = _exchange(capped_engine, _code(capped_engine))
    assert original.refresh_token is not None

    clock.now = 90
    rotated = capped_engine.refresh(client, original.refresh_token)
    assert rotated.refresh_token is not None
    clock.now = 124
    last = capped_engine.refresh(client, rotated.refresh_token)
    assert last.refresh_token is not None

    clock.now = 125
    with pytest.raises(OAuthError, match="invalid_grant"):
        capped_engine.refresh(client, last.refresh_token)
