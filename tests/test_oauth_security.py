"""Contract checks for fixture identity, signed tokens and device authorization."""

from __future__ import annotations

import base64
import re
from dataclasses import replace
from hashlib import sha256
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import BaseModel

from semblance import SemblanceAPI
from semblance.oauth import (
    ClientRegistration,
    OAuthEngine,
    OAuthError,
    OAuthGrantType,
    OAuthPolicy,
)
from semblance.oauth_device import DEVICE_GRANT, DeviceStore
from semblance.oauth_http import (
    OAuthDeviceConfig,
    OAuthDiscoveryConfig,
    OAuthLoginConfig,
    OAuthTestUser,
    create_oauth_router,
)
from semblance.oidc import OIDCProvider
from semblance.security import (
    CredentialScheme,
    Principal,
    SecurityPolicy,
    SecurityProfile,
    oauth_verifier,
)
from semblance.security_controls import Controls, Quota

_CALLBACK = "http://testserver/callback"
_VERIFIER = "verifier" * 8
_CHALLENGE = (
    base64.urlsafe_b64encode(sha256(_VERIFIER.encode()).digest()).decode().rstrip("=")
)
_TEST_PASSWORD = "fixture-only"
_POLICY = OAuthPolicy(10, 60, 300, 0, refresh_scope="offline_access")
_CLIENTS = (
    ClientRegistration("browser", redirect_uris=(_CALLBACK,), scopes=("read",)),
    ClientRegistration("reader", "local-reader", scopes=("read",)),
    ClientRegistration("another", "local-other", scopes=("read",)),
)
_LOGIN = OAuthLoginConfig(
    (OAuthTestUser("alice", _TEST_PASSWORD), OAuthTestUser("bob", "other-fixture"))
)


def _client(
    issuer: OAuthEngine,
    login: OAuthLoginConfig = _LOGIN,
    device: OAuthDeviceConfig | None = None,
    *,
    auto_approve: bool = True,
) -> TestClient:
    app = FastAPI()
    app.include_router(
        create_oauth_router(
            issuer,
            auto_approve=auto_approve,
            login=login,
            device=device,
            introspection_path="/oauth/introspect",
            introspection_clients=("reader",),
        )
    )
    return TestClient(app, follow_redirects=False)


def _transaction(html: str) -> str:
    field = re.search(r'name="transaction" value="([^"]+)"', html)
    assert field
    return field.group(1)


def _begin(client: TestClient, *, scope: str = "read offline_access") -> str:
    login = client.get(
        "/oauth/authorize",
        params={
            "response_type": "code",
            "redirect_uri": _CALLBACK,
            "client_id": "browser",
            "scope": scope,
            "state": "client-state",
            "nonce": "client-nonce",
            "code_challenge": _CHALLENGE,
            "code_challenge_method": "S256",
        },
    )
    assert login.status_code == 200
    assert _TEST_PASSWORD not in login.text
    return _transaction(login.text)


def _approve(
    client: TestClient,
    transaction: str,
    password: str = _TEST_PASSWORD,
    *,
    subject: str = "alice",
) -> str:
    decision = client.post(
        "/oauth/consent",
        data={
            "transaction": transaction,
            "decision": "allow",
            "subject": subject,
            "password": password,
        },
    )
    assert decision.status_code == 302, decision.text
    callback = parse_qs(urlsplit(decision.headers["location"]).query)
    assert callback["state"] == ["client-state"]
    return callback["code"][0]


def _exchange(client: TestClient, code: str) -> dict[str, str]:
    token = client.post(
        "/oauth/token",
        data={
            "grant_type": "authorization_code",
            "client_id": "browser",
            "redirect_uri": _CALLBACK,
            "code": code,
            "code_verifier": _VERIFIER,
        },
    )
    assert token.status_code == 200, token.text
    return token.json()


def test_each_browser_token_has_its_own_credential_quota() -> None:
    class Record(BaseModel):
        pass

    engine = OAuthEngine(_CLIENTS, _POLICY)
    profile = SecurityProfile(
        principals={name: Principal(name) for name in ("alice", "bob")},
        schemes={"bearer": CredentialScheme("oauth", verifier=oauth_verifier(engine))},
        default=SecurityPolicy(requirements=(("bearer",),)),
        controls=Controls(quotas=(Quota(1, window=60, key="credential"),)),
        clock=lambda: 0.0,
    )
    api = SemblanceAPI(security_profile=profile)
    api.get("/record", input=Record, output=Record)(lambda: None)
    app = api.as_fastapi()
    app.include_router(create_oauth_router(engine, login=_LOGIN))
    with TestClient(app, follow_redirects=False) as client:
        alice_token = _exchange(client, _approve(client, _begin(client)))[
            "access_token"
        ]
        bob_code = _approve(client, _begin(client), "other-fixture", subject="bob")
        bob_token = _exchange(client, bob_code)["access_token"]
        alice = {"Authorization": f"bEaReR   {alice_token}"}
        bob = {"Authorization": f"Bearer {bob_token}"}
        malformed = client.get(
            "/record", headers={"Authorization": f"Bearer\t{alice_token}"}
        )
        assert malformed.status_code == 401
        assert malformed.headers["www-authenticate"] == 'Bearer error="invalid_token"'
        assert client.get("/record", headers=alice).status_code == 200
        assert client.get("/record", headers=alice).status_code == 429
        assert client.get("/record", headers=bob).status_code == 200
        assert app.state.security.audit_events[-1].client == "browser"


def test_fixture_user_binding_refresh_revocation_and_introspection() -> None:
    engine = OAuthEngine(
        _CLIENTS, _POLICY, client_subjects={"reader": "machine-reader"}
    )
    with _client(engine) as browser, _client(engine) as other_browser:
        transaction = _begin(browser)
        form = {"transaction": transaction, "decision": "allow", "subject": "alice"}
        bad_context = other_browser.post(
            "/oauth/consent", data={**form, "password": _TEST_PASSWORD}
        )
        assert bad_context.json()["error"] == "invalid_request"
        bad_password = browser.post(
            "/oauth/consent", data={**form, "password": "wrong"}
        )
        assert bad_password.json()["error"] == "access_denied"
        assert _TEST_PASSWORD not in bad_password.text
        token = _exchange(browser, _approve(browser, transaction))
        assert browser.post("/oauth/consent", data=form).status_code == 400

        original = engine.resolve_access_token(token["access_token"])
        assert original and original.user_authenticated
        assert (original.subject, original.client_id) == ("alice", "browser")
        refreshed = browser.post(
            "/oauth/token",
            data={
                "grant_type": "refresh_token",
                "client_id": "browser",
                "refresh_token": token["refresh_token"],
            },
        )
        assert refreshed.status_code == 200
        replacement = refreshed.json()["access_token"]
        access = engine.resolve_access_token(replacement)
        assert access and access.user_authenticated and access.subject == "alice"

        form = {"token": replacement}
        introspection = browser.post(
            "/oauth/introspect", data=form, auth=("reader", "local-reader")
        )
        assert introspection.json()["sub"] == "alice"
        assert (
            browser.post(
                "/oauth/introspect", data=form, auth=("another", "local-other")
            ).status_code
            == 401
        )
        revoked = browser.post("/oauth/revoke", data={"client_id": "browser", **form})
        assert revoked.status_code == 200
        assert browser.post(
            "/oauth/introspect", data=form, auth=("reader", "local-reader")
        ).json() == {"active": False}
        machine = browser.post(
            "/oauth/token",
            data={"grant_type": "client_credentials"},
            auth=("reader", "local-reader"),
        )
        assert machine.status_code == 200
        issued = engine.resolve_access_token(machine.json()["access_token"])
        assert (
            issued
            and not issued.user_authenticated
            and issued.subject == "machine-reader"
        )


def test_oidc_userinfo_distinguishes_scope_from_invalid_credentials() -> None:
    pytest.importorskip("jwt")
    pytest.importorskip("cryptography")
    now = [3000.0]
    provider = OIDCProvider("http://testserver", "fixture-api", clock=lambda: now[0])
    engine = OAuthEngine(_CLIENTS, _POLICY, oidc=provider, clock=lambda: now[0])
    endpoint = "/oauth/userinfo"
    with _client(engine) as browser:
        missing = browser.get(endpoint)
        assert missing.status_code == 401
        assert missing.headers["www-authenticate"] == "Bearer"
        assert missing.json() == {}

        user = _exchange(browser, _approve(browser, _begin(browser, scope="read")))
        user_headers = {"Authorization": f"bEaReR   {user['access_token']}"}
        insufficient = browser.get(endpoint, headers=user_headers)
        assert insufficient.status_code == 403
        assert insufficient.json() == {"error": "insufficient_scope"}
        assert (
            insufficient.headers["www-authenticate"]
            == 'Bearer error="insufficient_scope", scope="openid"'
        )

        for value in ("Bearer", f"Bearer\t{user['access_token']}"):
            malformed = browser.get(endpoint, headers={"Authorization": value})
            assert malformed.status_code == 401
            assert (
                malformed.headers["www-authenticate"] == 'Bearer error="invalid_token"'
            )
            assert malformed.json() == {"error": "invalid_token"}

        repeated = browser.get(endpoint, headers=list(user_headers.items()) * 2)
        assert repeated.status_code == 401
        assert repeated.headers["www-authenticate"] == "Bearer"
        assert repeated.json() == {}

        service = browser.post(
            "/oauth/token",
            data={"grant_type": "client_credentials"},
            auth=("reader", "local-reader"),
        )
        assert service.status_code == 200
        service_headers = {"Authorization": f"Bearer {service.json()['access_token']}"}
        wrong_token_type = browser.get(endpoint, headers=service_headers)
        now[0] += _POLICY.access_token_ttl
        expired = browser.get(endpoint, headers=user_headers)
        for invalid in (wrong_token_type, expired):
            assert invalid.status_code == 401
            assert invalid.headers["www-authenticate"] == 'Bearer error="invalid_token"'
            assert invalid.json() == {"error": "invalid_token"}


def test_oidc_discovery_token_type_nonce_and_key_rotation() -> None:
    pytest.importorskip("jwt")
    pytest.importorskip("cryptography")
    now = [3000.0]
    provider = OIDCProvider("http://testserver", "fixture-api", clock=lambda: now[0])
    engine = OAuthEngine(_CLIENTS, _POLICY, oidc=provider, clock=lambda: now[0])
    with _client(engine) as browser:
        discovery = browser.get("/.well-known/openid-configuration").json()
        assert discovery["issuer"] == provider.issuer
        assert discovery["jwks_uri"] == "http://testserver/oauth/jwks"
        userinfo = browser.get("/openapi.json").json()["paths"]["/oauth/userinfo"]
        assert userinfo["get"]["operationId"] != userinfo["post"]["operationId"]
        tokens = _exchange(
            browser,
            _approve(browser, _begin(browser, scope="openid read offline_access")),
        )
        access = tokens["access_token"]
        identity = tokens["id_token"]
        assert provider.verify_access(access) is not None
        assert provider.verify_access(identity) is None
        assert (
            provider.verify_identity(identity, "browser", nonce="client-nonce")
            is not None
        )
        assert (
            provider.verify_identity(identity, "another", nonce="client-nonce") is None
        )
        assert provider.verify_identity(identity, "browser", nonce="wrong") is None
        for method in ("GET", "POST"):
            assert browser.request(
                method, "/oauth/userinfo", headers={"Authorization": f"Bearer {access}"}
            ).json() == {"sub": "alice"}
        assert (
            browser.get(
                "/oauth/userinfo", headers={"Authorization": f"Bearer {identity}"}
            ).status_code
            == 401
        )
        keys = browser.get("/oauth/jwks").json()["keys"]
        assert len(keys) == 1 and "d" not in keys[0]
        old_kid = keys[0]["kid"]
        provider.rotate()
        assert len(browser.get("/oauth/jwks").json()["keys"]) == 2
        assert engine.resolve_access_token(access) is not None
        provider.retire(old_kid)
        assert engine.resolve_access_token(access) is None
        refreshed = browser.post(
            "/oauth/token",
            data={
                "grant_type": "refresh_token",
                "client_id": "browser",
                "refresh_token": tokens["refresh_token"],
            },
        )
        assert refreshed.status_code == 200
        replacement = refreshed.json()["access_token"]
        assert engine.resolve_access_token(replacement) is not None


@pytest.mark.parametrize(
    ("prompt", "redirect_uri", "auto_approve", "error"),
    [
        ("none", _CALLBACK, True, "login_required"),
        ("none login", _CALLBACK, True, "invalid_request"),
        ("login none", _CALLBACK, True, "invalid_request"),
        ("none", "http://testserver/unregistered", True, "invalid_request"),
        ("login", _CALLBACK, True, None),
        ("none", _CALLBACK, False, "access_denied"),
        ("none login", _CALLBACK, False, "invalid_request"),
    ],
)
def test_oidc_browser_prompt_contract(
    prompt: str, redirect_uri: str, auto_approve: bool, error: str | None
) -> None:
    pytest.importorskip("jwt")
    pytest.importorskip("cryptography")
    provider = OIDCProvider("http://testserver", "fixture-api")
    engine = OAuthEngine(_CLIENTS, _POLICY, oidc=provider)
    state = "client-state" if error is None else "fixture+state & continuation"

    with _client(engine, auto_approve=auto_approve) as browser:
        response = browser.get(
            "/oauth/authorize",
            params={
                "response_type": "code",
                "redirect_uri": redirect_uri,
                "client_id": "browser",
                "scope": "openid read",
                "state": state,
                "code_challenge": _CHALLENGE,
                "code_challenge_method": "S256",
                "prompt": prompt,
            },
        )
        if error is None:
            assert response.status_code == 200
            assert response.headers["content-type"].startswith("text/html")
            assert "<form" in response.text
            tokens = _exchange(browser, _approve(browser, _transaction(response.text)))
            assert provider.verify_identity(tokens["id_token"], "browser") is not None
            return

    assert "set-cookie" not in response.headers
    assert "<form" not in response.text
    if redirect_uri == _CALLBACK:
        assert response.status_code == 302
        location = urlsplit(response.headers["location"])
        assert location._replace(query="").geturl() == _CALLBACK
        assert parse_qs(location.query) == {
            "error": [error],
            "state": [state],
        }
    else:
        assert response.status_code == 400
        assert "location" not in response.headers
        assert response.json()["error"] == error


def test_oauth_and_oidc_clocks_share_expiry_boundary() -> None:
    pytest.importorskip("jwt")
    pytest.importorskip("cryptography")
    epoch_start = 1_700_000_000
    elapsed = 0.0
    ttl = _POLICY.access_token_ttl
    provider = OIDCProvider(
        "http://testserver", "fixture-api", clock=lambda: epoch_start + elapsed
    )
    engine = OAuthEngine(_CLIENTS, _POLICY, oidc=provider, clock=lambda: elapsed)

    with _client(engine) as browser:
        response = browser.post(
            "/oauth/token",
            data={"grant_type": "client_credentials"},
            auth=("reader", "local-reader"),
        )
    assert response.status_code == 200
    token = response.json()["access_token"]

    claims = provider.verify_access(token)
    assert claims is not None
    assert claims["iat"] == epoch_start
    assert claims["exp"] == epoch_start + ttl
    access = engine.resolve_access_token(token)
    assert access is not None
    assert access.expires_at == ttl

    elapsed = ttl - 0.25
    assert provider.verify_access(token) is not None
    assert engine.resolve_access_token(token) is not None

    elapsed = ttl
    assert provider.verify_access(token) is None
    assert engine.resolve_access_token(token) is None


@pytest.mark.parametrize("scope", ["read", "openid read", "openid read offline_access"])
def test_device_exchange_returns_id_token_for_granted_openid_scope(scope: str) -> None:
    pytest.importorskip("jwt")
    pytest.importorskip("cryptography")
    issued_at = 1_700_000_000
    provider = OIDCProvider("http://testserver", "fixture-api", clock=lambda: issued_at)
    device_client = replace(
        _CLIENTS[0], redirect_uris=(), grant_types=(DEVICE_GRANT, "refresh_token")
    )
    policy = replace(_POLICY, grant_types=(DEVICE_GRANT, "refresh_token"))
    engine = OAuthEngine(
        (device_client, _CLIENTS[1]), policy, oidc=provider, clock=lambda: 0.0
    )
    login = OAuthLoginConfig((OAuthTestUser("alice"),), mode="picker")
    device = OAuthDeviceConfig()

    with _client(engine, login, device) as client:
        discovery = client.get("/.well-known/openid-configuration").json()
        assert DEVICE_GRANT in discovery["grant_types_supported"]
        assert "openid" in discovery["scopes_supported"]
        assert discovery["device_authorization_endpoint"].endswith(
            device.authorization_path
        )
        assert discovery["id_token_signing_alg_values_supported"] == ["RS256"]
        openapi = client.get("/openapi.json").json()
        token_response = openapi["paths"]["/oauth/token"]["post"]["responses"]["200"]
        schema_name = token_response["content"]["application/json"]["schema"][
            "$ref"
        ].rsplit("/", 1)[-1]
        schema = openapi["components"]["schemas"][schema_name]
        assert "id_token" in schema["properties"]
        assert "id_token" not in schema["required"]

        start = client.post(
            device.authorization_path,
            data={"client_id": device_client.client_id, "scope": scope},
        )
        assert start.status_code == 200, start.text
        details = start.json()
        verify = client.get(details["verification_uri_complete"])
        approval = client.post(
            device.verification_path,
            data={
                "user_code": details["user_code"],
                "decision": "allow",
                "subject": "alice",
                "transaction": _transaction(verify.text),
            },
        )
        assert approval.status_code == 200, approval.text
        response = client.post(
            "/oauth/token",
            data={
                "grant_type": DEVICE_GRANT,
                "client_id": device_client.client_id,
                "device_code": details["device_code"],
            },
        )

    assert response.status_code == 200, response.text
    body = response.json()
    granted_scopes = scope.split()
    assert body["scope"].split() == granted_scopes
    assert ("refresh_token" in body) == ("offline_access" in granted_scopes)
    assert ("id_token" in body) == ("openid" in granted_scopes)
    access = engine.resolve_access_token(body["access_token"])
    assert access and access.subject == "alice" and access.user_authenticated
    if "id_token" in body:
        claims = provider.verify_identity(body["id_token"], device_client.client_id)
        assert claims is not None
        assert claims["iss"] == provider.issuer
        assert claims["aud"] == device_client.client_id
        assert claims["sub"] == "alice"
        assert claims["iat"] == issued_at
        assert claims["exp"] == issued_at + body["expires_in"]
        assert "nonce" not in claims


@pytest.mark.parametrize("with_refresh", [False, True])
def test_device_exchange_can_retry_after_id_token_signing_fails(
    monkeypatch: pytest.MonkeyPatch, with_refresh: bool
) -> None:
    pytest.importorskip("jwt")
    pytest.importorskip("cryptography")
    provider = OIDCProvider("http://testserver", "fixture-api")
    grants = (DEVICE_GRANT, "refresh_token")
    registration = replace(_CLIENTS[0], redirect_uris=(), grant_types=grants)
    policy = replace(_POLICY, grant_types=grants)
    engine = OAuthEngine((registration,), policy, oidc=provider, clock=lambda: 0.0)
    client = engine.authenticate(registration.client_id, None)
    store = DeviceStore(OAuthDeviceConfig(confirmation_required=True), engine)
    scopes = ("openid", "offline_access") if with_refresh else ("openid",)
    device_code, user_code = store.start(client, scopes)
    login = OAuthLoginConfig((OAuthTestUser("alice"),), mode="picker")
    confirmation = store.approve(user_code, "allow", "alice", "", login)
    assert confirmation is not None

    def fail_signing(*args: object) -> str:
        raise RuntimeError("fixture signing failed")

    with monkeypatch.context() as patch:
        patch.setattr(provider, "issue_identity", fail_signing)
        with pytest.raises(RuntimeError, match="fixture signing failed"):
            store.poll(client, device_code, confirmation)

    assert not engine._tokens
    assert not engine._refresh_tokens

    tokens = store.poll(client, device_code, confirmation)
    assert tokens.id_token is not None
    assert set(engine._tokens) == {tokens.access_token}
    if with_refresh:
        assert tokens.refresh_token is not None
        assert set(engine._refresh_tokens) == {tokens.refresh_token}
    else:
        assert not engine._refresh_tokens


@pytest.mark.parametrize("confirmation_required", [False, True])
@pytest.mark.parametrize(
    ("issuer_refresh", "client_refresh"), [(True, True), (True, False), (False, True)]
)
def test_device_grant_binds_client_subject_and_optional_confirmation(
    confirmation_required: bool,
    issuer_refresh: bool,
    client_refresh: bool,
) -> None:
    now = [0.0]
    issuer_grants = (
        (DEVICE_GRANT, "refresh_token") if issuer_refresh else (DEVICE_GRANT,)
    )
    client_grants = (
        (DEVICE_GRANT, "refresh_token") if client_refresh else (DEVICE_GRANT,)
    )
    browser = replace(_CLIENTS[0], redirect_uris=(), grant_types=client_grants)
    reader = replace(_CLIENTS[1], grant_types=(DEVICE_GRANT,))
    policy = replace(_POLICY, grant_types=(*issuer_grants, "client_credentials"))
    allow_refresh = issuer_refresh and client_refresh
    engine = OAuthEngine((browser, reader), policy, clock=lambda: now[0])
    login = OAuthLoginConfig((OAuthTestUser("alice"),), mode="picker")
    device = OAuthDeviceConfig(confirmation_required=confirmation_required, interval=4)
    with _client(engine, login, device) as client:
        discovery = client.get("/.well-known/oauth-authorization-server").json()
        assert discovery["device_authorization_endpoint"].endswith(
            device.authorization_path
        )
        assert DEVICE_GRANT in discovery["grant_types_supported"]
        assert (
            "device_code"
            in client.get("/openapi.json").json()["paths"]["/oauth/token"]["post"][
                "requestBody"
            ]["content"]["application/x-www-form-urlencoded"]["schema"]["properties"]
        )
        start = client.post(
            device.authorization_path,
            data={
                "client_id": "browser",
                "scope": "read offline_access",
            },
        )
        assert start.status_code == 200, start.text
        details = start.json()
        assert details["interval"] == device.interval
        assert details["expires_in"] == device.expires_in
        token_form = {
            "grant_type": DEVICE_GRANT,
            "client_id": "browser",
            "device_code": details["device_code"],
        }
        assert (
            client.post("/oauth/token", data=token_form).json()["error"]
            == "authorization_pending"
        )
        now[0] += device.interval - 1
        assert (
            client.post("/oauth/token", data=token_form).json()["error"] == "slow_down"
        )
        backoff = device.interval + 5
        # Neither the original interval nor the first backoff is enough after slow_down.
        for previous_interval in (device.interval, backoff):
            now[0] += previous_interval
            assert (
                client.post("/oauth/token", data=token_form).json()["error"]
                == "slow_down"
            )
            backoff += 5
        now[0] += backoff
        assert (
            client.post("/oauth/token", data=token_form).json()["error"]
            == "authorization_pending"
        )
        verify = client.get(details["verification_uri_complete"])
        approved = client.post(
            device.verification_path,
            data={
                "user_code": details["user_code"],
                "decision": "allow",
                "subject": "alice",
                "transaction": _transaction(verify.text),
            },
        )
        assert approved.status_code == 200, approved.text
        if confirmation_required:
            assert (
                client.post("/oauth/token", data=token_form).json()["error"]
                == "slow_down"
            )
            for code_field in ({}, {"confirmation_code": "  "}, {}):
                now[0] += backoff + 5
                missing_confirmation = client.post(
                    "/oauth/token", data={**token_form, **code_field}
                ).json()
                assert missing_confirmation["error"] == "invalid_request"
            for _ in range(2):
                wrong_confirmation = client.post(
                    "/oauth/token", data={**token_form, "confirmation_code": "wrong"}
                ).json()
                assert wrong_confirmation["error"] == "invalid_request"
                assert (
                    wrong_confirmation["error_description"]
                    == "Invalid confirmation code"
                )
            found = re.search(r"<code>([^<]+)</code>", approved.text)
            assert found
            token_form["confirmation_code"] = found.group(1).lower().replace("-", "")
        else:
            now[0] += backoff
        others = client.post(
            "/oauth/token",
            data={**token_form, "client_id": "reader", "client_secret": "local-reader"},
        )
        assert others.json()["error"] == "invalid_grant"
        success = client.post("/oauth/token", data=token_form)
        assert success.status_code == 200, success.text
        body = success.json()
        assert ("refresh_token" in body) is allow_refresh
        assert "id_token" not in body
        access = engine.resolve_access_token(body["access_token"])
        assert access and access.subject == "alice" and access.user_authenticated
        if allow_refresh:
            refreshed = client.post(
                "/oauth/token",
                data={
                    "grant_type": "refresh_token",
                    "client_id": "browser",
                    "refresh_token": body["refresh_token"],
                },
            )
            assert refreshed.status_code == 200, refreshed.text
        assert (
            client.post("/oauth/token", data=token_form).json()["error"]
            == "invalid_grant"
        )

        expiration_details = client.post(
            device.authorization_path, data={"client_id": "browser"}
        ).json()
        now[0] += device.expires_in
        expired = client.post(
            "/oauth/token",
            data={**token_form, "device_code": expiration_details["device_code"]},
        )
        assert expired.json()["error"] == "expired_token"


@pytest.mark.parametrize(
    ("grant_types", "allowlist"),
    [(None, ()), (("client_credentials",), ("reader",)), ((DEVICE_GRANT,), ("other",))],
)
def test_device_endpoints_require_client_grant_and_allowlist(
    grant_types: tuple[OAuthGrantType, ...] | None,
    allowlist: tuple[str, ...],
) -> None:
    reader = replace(_CLIENTS[1], grant_types=grant_types)
    policy = replace(_POLICY, grant_types=(DEVICE_GRANT, "client_credentials"))
    engine = OAuthEngine((reader,), policy)
    device = OAuthDeviceConfig(allowed_client_ids=allowlist)
    credentials = {"client_id": reader.client_id, "client_secret": "local-reader"}
    with _client(engine, device=device) as client:
        start = client.post(device.authorization_path, data=credentials)
        assert start.json()["error"] == "unauthorized_client"
        poll = client.post(
            "/oauth/token",
            data={**credentials, "grant_type": DEVICE_GRANT, "device_code": "unknown"},
        )
        assert poll.json()["error"] == "unauthorized_client"
    if DEVICE_GRANT not in (grant_types or ()):
        handle = engine.authenticate(reader.client_id, credentials["client_secret"])
        with pytest.raises(OAuthError) as denied:
            engine.issue_device_token(
                handle, subject="alice", scopes=("read",), generation=0
            )
        assert denied.value.error == "unauthorized_client"


@pytest.mark.parametrize(
    ("grants", "router_enabled"),
    [
        (_POLICY.grant_types, True),
        ((*_POLICY.grant_types, DEVICE_GRANT), False),
        ((DEVICE_GRANT,), False),
    ],
)
def test_device_discovery_and_token_endpoint_require_issuer_and_router_opt_in(
    grants: tuple[OAuthGrantType, ...],
    router_enabled: bool,
) -> None:
    reader = replace(_CLIENTS[1], grant_types=(DEVICE_GRANT,))
    engine = OAuthEngine((reader,), replace(_POLICY, grant_types=grants))
    device = OAuthDeviceConfig()
    app = FastAPI()
    app.include_router(
        create_oauth_router(
            engine,
            login=_LOGIN if router_enabled else None,
            device=device if router_enabled else None,
            discovery=OAuthDiscoveryConfig(
                ("/.well-known/oauth-authorization-server",)
            ),
        )
    )
    with TestClient(app) as client:
        discovery = client.get("/.well-known/oauth-authorization-server").json()
        assert "device_authorization_endpoint" not in discovery
        assert DEVICE_GRANT not in discovery["grant_types_supported"]
        assert client.post(device.authorization_path).status_code == 404
        assert client.get(device.verification_path).status_code == 404
        schema = app.openapi()["paths"]["/oauth/token"]["post"]["requestBody"][
            "content"
        ]["application/x-www-form-urlencoded"]["schema"]
        assert "device_code" not in schema.get("properties", {})
        if grants == (DEVICE_GRANT,):
            assert schema == {"not": {}}
        token = client.post(
            "/oauth/token",
            data={
                "client_id": reader.client_id,
                "client_secret": "local-reader",
                "grant_type": DEVICE_GRANT,
                "device_code": "unknown",
            },
        )
        assert token.json()["error"] == "unsupported_grant_type"
