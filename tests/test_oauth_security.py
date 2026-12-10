"""Contract checks for fixture identity, signed tokens and device authorization."""

from __future__ import annotations

import base64
import re
from hashlib import sha256
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import BaseModel

from semblance import SemblanceAPI
from semblance.oauth import ClientRegistration, OAuthEngine, OAuthPolicy
from semblance.oauth_device import DEVICE_GRANT
from semblance.oauth_http import (
    OAuthDeviceConfig,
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
) -> TestClient:
    app = FastAPI()
    app.include_router(
        create_oauth_router(
            issuer,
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
        alice = {"Authorization": f"Bearer {alice_token}"}
        bob = {"Authorization": f"Bearer {bob_token}"}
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
        assert browser.get(
            "/oauth/userinfo", headers={"Authorization": f"Bearer {access}"}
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
        now[0] += 10
        assert provider.verify_access(replacement) is None


@pytest.mark.parametrize("confirmation_required", [False, True])
def test_device_grant_binds_client_subject_and_optional_confirmation(
    confirmation_required: bool,
) -> None:
    now = [0.0]
    engine = OAuthEngine(_CLIENTS, _POLICY, clock=lambda: now[0])
    login = OAuthLoginConfig((OAuthTestUser("alice"),), mode="picker")
    device = OAuthDeviceConfig(confirmation_required=confirmation_required)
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
        token_form = {
            "grant_type": DEVICE_GRANT,
            "client_id": "browser",
            "device_code": details["device_code"],
        }
        assert (
            client.post("/oauth/token", data=token_form).json()["error"]
            == "authorization_pending"
        )
        if not confirmation_required:
            assert (
                client.post("/oauth/token", data=token_form).json()["error"]
                == "slow_down"
            )
            now[0] = 10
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
                == "invalid_request"
            )
            found = re.search(r"<code>([^<]+)</code>", approved.text)
            assert found
            token_form["confirmation_code"] = found.group(1).lower().replace("-", "")
        others = client.post(
            "/oauth/token",
            data={**token_form, "client_id": "reader", "client_secret": "local-reader"},
        )
        assert others.json()["error"] == "invalid_grant"
        success = client.post("/oauth/token", data=token_form)
        assert success.status_code == 200, success.text
        body = success.json()
        assert body["refresh_token"]
        access = engine.resolve_access_token(body["access_token"])
        assert access and access.subject == "alice" and access.user_authenticated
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
