"""Contract coverage for Databricks workspace OAuth endpoints."""

from urllib.parse import quote_plus

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from semblance.oauth import DEVICE_GRANT
from semblance.oauth_http import OAuthDeviceConfig, OAuthLoginConfig, OAuthTestUser
from semblance.security import (
    CredentialScheme,
    FixtureCredential,
    Principal,
    SecurityPolicy,
    SecurityProfile,
)
from semblance_databricks import (
    DatabricksMock,
    DatabricksMockConfig,
    OAuthClientCredentials,
    oauth,
)

_DISCOVERY_PATH = "/oidc/.well-known/oauth-authorization-server"
_TOKEN_PATH = "/oidc/v1/token"
_CLUSTERS_PATH = "/api/2.1/clusters/list"


def _client(
    *,
    root_path: str = "",
    ttl: int = 3600,
    client_id: str = "service-principal",
    client_secret: str = "service-secret",
    basic_auth_form_encoded: bool = False,
) -> TestClient:
    mock = DatabricksMock(
        DatabricksMockConfig(
            auth="strict",
            oauth_clients=(OAuthClientCredentials(client_id, client_secret),),
            oauth_access_token_ttl=ttl,
            oauth_basic_auth_form_encoded=basic_auth_form_encoded,
        )
    ).load_bundled_fixture()
    return TestClient(mock.as_fastapi(), root_path=root_path)


def _user_client(
    *,
    rotate: bool = False,
    absolute_ttl: int | None = None,
    client_secret: str | None = None,
    security: SecurityProfile | None = None,
) -> TestClient:
    mock = DatabricksMock(
        DatabricksMockConfig(
            auth="strict" if security is None else "optional",
            security=security,
            oauth_clients=(
                OAuthClientCredentials(
                    "user-app",
                    client_secret,
                    redirect_uris=("http://localhost:8020/callback",),
                ),
            ),
            oauth_access_token_ttl=60,
            oauth_refresh_token_ttl=300,
            oauth_refresh_token_rotation=rotate,
            oauth_absolute_session_ttl=absolute_ttl,
        )
    ).load_bundled_fixture()
    return TestClient(mock.as_fastapi())


def test_workspace_device_flow_requires_explicit_client_opt_in() -> None:
    device = OAuthDeviceConfig(authorization_path="/oidc/v1/device/auth")
    mock = DatabricksMock(
        DatabricksMockConfig(
            auth="strict",
            oauth_clients=(
                OAuthClientCredentials("device-app", grant_types=(DEVICE_GRANT,)),
                OAuthClientCredentials("service-principal", "service-secret"),
            ),
            oauth_device=device,
            oauth_login=OAuthLoginConfig((OAuthTestUser("alice"),), mode="picker"),
        )
    )
    with TestClient(mock.as_fastapi()) as client:
        metadata = client.get(_DISCOVERY_PATH).json()
        assert DEVICE_GRANT in metadata["grant_types_supported"]
        assert metadata["device_authorization_endpoint"].endswith(
            device.authorization_path
        )
        started = client.post(
            device.authorization_path, data={"client_id": "device-app"}
        )
        assert started.status_code == 200
        service = {"client_id": "service-principal", "client_secret": "service-secret"}
        denied = client.post(device.authorization_path, data=service)
        assert denied.json()["error"] == "unauthorized_client"
        service_token = client.post(
            _TOKEN_PATH,
            data={**service, "grant_type": "client_credentials", "scope": "all-apis"},
        )
        assert service_token.status_code == 200


def _issue_user_token(client: TestClient, scope: str) -> dict[str, object]:
    import base64
    import hashlib
    from urllib.parse import parse_qs, urlsplit

    verifier = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-._~"
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
    challenge = challenge.rstrip(b"=").decode()
    redirect_uri = "http://localhost:8020/callback"
    authorize = client.get(
        "/oidc/v1/authorize",
        params={
            "response_type": "code",
            "client_id": "user-app",
            "redirect_uri": redirect_uri,
            "scope": scope,
            "state": "sdk-state",
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        },
        follow_redirects=False,
    )
    assert authorize.status_code == 302
    code = parse_qs(urlsplit(authorize.headers["location"]).query)["code"][0]
    token = client.post(
        _TOKEN_PATH,
        data={
            "grant_type": "authorization_code",
            "client_id": "user-app",
            "code": code,
            "code_verifier": verifier,
            "redirect_uri": redirect_uri,
        },
    )
    assert token.status_code == 200
    return token.json()


def test_workspace_oauth_discovery_describes_client_credentials() -> None:
    response = _client().get(_DISCOVERY_PATH)

    assert response.status_code == 200
    assert response.json() == {
        "issuer": "http://testserver/oidc",
        "authorization_endpoint": "http://testserver/oidc/v1/authorize",
        "token_endpoint": "http://testserver/oidc/v1/token",
        "grant_types_supported": [
            "authorization_code",
            "refresh_token",
            "client_credentials",
        ],
        "token_endpoint_auth_methods_supported": [
            "none",
            "client_secret_basic",
            "client_secret_post",
        ],
        "response_types_supported": ["code"],
        "code_challenge_methods_supported": ["S256"],
        "scopes_supported": ["all-apis", "offline_access"],
    }


def test_openid_configuration_path_is_an_endpoint_discovery_alias() -> None:
    response = _client().get("/oidc/.well-known/openid-configuration")

    assert response.status_code == 200
    assert response.json()["authorization_endpoint"] == (
        "http://testserver/oidc/v1/authorize"
    )
    assert "subject_types_supported" not in response.json()
    assert "id_token_signing_alg_values_supported" not in response.json()


def test_oidc_configuration_proxy_prefix_is_advertised_once() -> None:
    client = _client(root_path="/workspace")
    response = client.get("/workspace/oidc/.well-known/openid-configuration")

    assert response.status_code == 200
    metadata = response.json()
    assert metadata["issuer"] == "http://testserver/workspace/oidc"
    assert metadata["authorization_endpoint"] == (
        "http://testserver/workspace/oidc/v1/authorize"
    )
    assert metadata["token_endpoint"] == "http://testserver/workspace/oidc/v1/token"


def test_databricks_oauth_does_not_advertise_revocation_endpoint() -> None:
    client = _client()
    token = client.post(
        _TOKEN_PATH,
        auth=("service-principal", "service-secret"),
        data={"grant_type": "client_credentials"},
    ).json()["access_token"]
    schema = client.get(
        "/openapi.json", headers={"Authorization": f"Bearer {token}"}
    ).json()

    assert "/oidc/v1/revoke" not in schema["paths"]


def test_oauth_discovery_includes_proxy_prefix_once() -> None:
    client = _client(root_path="/workspace")
    discovery = client.get(f"/workspace{_DISCOVERY_PATH}")

    assert discovery.status_code == 200
    metadata = discovery.json()
    assert metadata["issuer"] == "http://testserver/workspace/oidc"
    assert metadata["token_endpoint"] == f"http://testserver/workspace{_TOKEN_PATH}"
    token = client.post(
        metadata["token_endpoint"],
        auth=("service-principal", "service-secret"),
        data={"grant_type": "client_credentials"},
    )
    assert token.status_code == 200


def test_oauth_discovery_includes_proxy_prefix_once_for_mounted_workspace() -> None:
    mock = DatabricksMock(
        DatabricksMockConfig(
            auth="strict",
            oauth_clients=(
                OAuthClientCredentials("service-principal", "service-secret"),
            ),
        )
    )
    app = FastAPI()
    app.mount("/workspace", mock.as_fastapi())

    with TestClient(app, root_path="/gateway") as client:
        root = "/gateway/workspace"
        discovery = client.get(f"{root}{_DISCOVERY_PATH}")
        assert discovery.status_code == 200
        metadata = discovery.json()
        assert metadata["issuer"] == f"http://testserver{root}/oidc"
        assert metadata["token_endpoint"] == f"http://testserver{root}{_TOKEN_PATH}"
        token = client.post(
            metadata["token_endpoint"],
            auth=("service-principal", "service-secret"),
            data={"grant_type": "client_credentials"},
        )
        assert token.status_code == 200


def test_oauth_config_preserves_positional_error_rate() -> None:
    config = DatabricksMockConfig(42, "optional", (), 0.25)
    assert config.error_rate == 0.25
    assert config.oauth_clients == ()


def test_oauth_config_validates_databricks_refresh_policy() -> None:
    with pytest.raises(ValueError, match="at least oauth_access_token_ttl"):
        DatabricksMockConfig(
            oauth_access_token_ttl=600,
            oauth_refresh_token_ttl=300,
        )
    with pytest.raises(ValueError, match="between 300 and 7776000"):
        DatabricksMockConfig(oauth_refresh_token_ttl=299)
    with pytest.raises(ValueError, match="requires oauth_refresh_token_rotation"):
        DatabricksMockConfig(
            oauth_absolute_session_ttl=604_800,
        )


def test_client_credentials_basic_issues_strict_workspace_token() -> None:
    client = _client()
    response = client.post(
        _TOKEN_PATH,
        auth=("service-principal", "service-secret"),
        data={"grant_type": "client_credentials", "scope": "all-apis"},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["token_type"] == "Bearer"
    assert body["expires_in"] == 3600
    assert body["scope"] == "all-apis"
    assert (
        client.get(
            _CLUSTERS_PATH,
            headers={"Authorization": f"Bearer {body['access_token']}"},
        ).status_code
        == 200
    )


@pytest.mark.parametrize("form_encoded", [False, True], ids=["raw", "form-encoded"])
def test_basic_auth_preserves_client_credentials(form_encoded: bool) -> None:
    client_id = "service+principal"
    client_secret = "service+secret%2B"
    client = _client(
        client_id=client_id,
        client_secret=client_secret,
        basic_auth_form_encoded=form_encoded,
    )
    auth = (client_id, client_secret)
    if form_encoded:
        auth = (quote_plus(client_id), quote_plus(client_secret))

    basic = client.post(
        _TOKEN_PATH,
        auth=auth,
        data={"grant_type": "client_credentials"},
    )
    form = client.post(
        _TOKEN_PATH,
        data={
            "grant_type": "client_credentials",
            "client_id": client_id,
            "client_secret": client_secret,
        },
    )

    assert basic.status_code == 200
    assert basic.json()["scope"] == "all-apis"
    assert form.status_code == 200
    assert form.json()["scope"] == "all-apis"


def test_client_credentials_form_auth_defaults_to_all_apis() -> None:
    client = _client()
    response = client.post(
        _TOKEN_PATH,
        data={
            "grant_type": "client_credentials",
            "client_id": "service-principal",
            "client_secret": "service-secret",
        },
    )

    assert response.status_code == 200
    assert response.json()["scope"] == "all-apis"
    assert "refresh_token" not in response.json()


def test_client_credentials_rejects_bad_secret_and_unapproved_scope() -> None:
    client = _client()
    bad_client = client.post(
        _TOKEN_PATH,
        auth=("service-principal", "wrong-secret"),
        data={"grant_type": "client_credentials", "scope": "all-apis"},
    )
    bad_scope = client.post(
        _TOKEN_PATH,
        auth=("service-principal", "service-secret"),
        data={"grant_type": "client_credentials", "scope": "clusters:read"},
    )
    m2m_offline_access = client.post(
        _TOKEN_PATH,
        auth=("service-principal", "service-secret"),
        data={"grant_type": "client_credentials", "scope": "offline_access"},
    )

    assert bad_client.status_code == 401
    assert bad_client.json()["error"] == "invalid_client"
    assert (
        bad_client.headers["www-authenticate"] == 'Basic realm="semblance-databricks"'
    )
    assert "wrong-secret" not in bad_client.text
    assert bad_scope.status_code == 400
    assert bad_scope.json()["error"] == "invalid_scope"
    assert m2m_offline_access.status_code == 400
    assert m2m_offline_access.json()["error"] == "invalid_scope"


def test_client_credentials_is_disabled_for_confidential_browser_client() -> None:
    client = _user_client(client_secret="user-secret")
    response = client.post(
        _TOKEN_PATH,
        auth=("user-app", "user-secret"),
        data={"grant_type": "client_credentials", "scope": "all-apis"},
    )

    assert response.status_code == 400
    assert response.json()["error"] == "unauthorized_client"


def test_client_credentials_rejects_mixed_auth_methods() -> None:
    response = _client().post(
        _TOKEN_PATH,
        auth=("service-principal", "service-secret"),
        data={
            "grant_type": "client_credentials",
            "client_id": "service-principal",
            "client_secret": "service-secret",
        },
    )
    assert response.status_code == 400
    assert response.json()["error"] == "invalid_request"


def test_client_credentials_rejects_malformed_basic_with_challenge() -> None:
    response = _client().post(
        _TOKEN_PATH,
        headers={"Authorization": "Basic invalid"},
        data={"grant_type": "client_credentials"},
    )
    assert response.status_code == 401
    assert response.json()["error"] == "invalid_client"
    assert response.headers["www-authenticate"] == 'Basic realm="semblance-databricks"'


@pytest.mark.parametrize("grant_type", ["authorization_code", "refresh_token"])
def test_browser_grants_require_their_grant_fields(grant_type: str) -> None:
    response = _client().post(
        _TOKEN_PATH,
        auth=("service-principal", "service-secret"),
        data={"grant_type": grant_type},
    )
    assert response.status_code == 400
    assert response.json()["error"] == "invalid_request"


def test_workspace_access_token_expires_at_configured_ttl(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    elapsed = 0.0
    monkeypatch.setattr(oauth, "monotonic", lambda: elapsed)
    client = _client(ttl=30)
    response = client.post(
        _TOKEN_PATH,
        auth=("service-principal", "service-secret"),
        data={"grant_type": "client_credentials"},
    )
    assert response.status_code == 200
    payload = response.json()
    assert payload["expires_in"] == 30
    headers = {"Authorization": f"Bearer {payload['access_token']}"}

    elapsed = 29
    assert client.get(_CLUSTERS_PATH, headers=headers).status_code == 200
    elapsed = 30
    expired = client.get(_CLUSTERS_PATH, headers=headers)
    assert expired.status_code == 401
    assert expired.json()["error_code"] == "UNAUTHENTICATED"


def test_pkce_authorization_code_and_public_client_refresh() -> None:
    import base64
    import hashlib

    client = _user_client()
    m2m = client.post(
        _TOKEN_PATH,
        data={"grant_type": "client_credentials", "client_id": "user-app"},
    )
    assert m2m.status_code == 400
    assert m2m.json()["error"] == "unauthorized_client"

    verifier = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-._~"
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
    challenge = challenge.rstrip(b"=").decode()
    redirect_uri = "http://localhost:8020/callback"
    authorize = client.get(
        "/oidc/v1/authorize",
        params={
            "response_type": "code",
            "client_id": "user-app",
            "redirect_uri": redirect_uri,
            "scope": "all-apis offline_access",
            "state": "sdk-state",
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        },
        follow_redirects=False,
    )

    assert authorize.status_code == 302
    from urllib.parse import parse_qs, urlsplit

    callback = parse_qs(urlsplit(authorize.headers["location"]).query)
    assert callback["state"] == ["sdk-state"]
    code = callback["code"][0]
    token = client.post(
        _TOKEN_PATH,
        data={
            "grant_type": "authorization_code",
            "client_id": "user-app",
            "code": code,
            "code_verifier": verifier,
            "redirect_uri": redirect_uri,
        },
    )

    assert token.status_code == 200
    body = token.json()
    assert body["scope"] == "all-apis offline_access"
    assert body["refresh_token"]
    assert (
        client.get(
            _CLUSTERS_PATH,
            headers={"Authorization": f"Bearer {body['access_token']}"},
        ).status_code
        == 200
    )

    refreshed = client.post(
        _TOKEN_PATH,
        data={
            "grant_type": "refresh_token",
            "client_id": "user-app",
            "refresh_token": body["refresh_token"],
        },
    )
    assert refreshed.status_code == 200
    assert refreshed.json()["refresh_token"] == body["refresh_token"]


def test_offline_only_access_token_cannot_call_workspace_apis() -> None:
    client = _user_client()
    body = _issue_user_token(client, "offline_access")

    response = client.get(
        _CLUSTERS_PATH,
        headers={"Authorization": f"Bearer {body['access_token']}"},
    )

    assert body["scope"] == "offline_access"
    assert response.status_code == 401
    assert response.json()["error_code"] == "UNAUTHENTICATED"


def test_workspace_security_profile_distinguishes_missing_native_scope() -> None:
    profile = SecurityProfile(
        principals={"user-app": Principal("user-app", kind="service")},
        schemes={
            "workspace": CredentialScheme("oauth"),
            "key": CredentialScheme(
                "api_key",
                name="X-Fixture-Key",
                credentials=(FixtureCredential("fallback", "user-app", "fixture-key"),),
            ),
        },
        default=SecurityPolicy(requirements=(("workspace",), ("key",))),
    )
    with _user_client(security=profile) as client:
        body = _issue_user_token(client, "offline_access")
        headers = {"Authorization": f"Bearer {body['access_token']}"}

        response = client.get(_CLUSTERS_PATH, headers=headers)
        assert response.status_code == 403
        assert response.json()["error_code"] == "PERMISSION_DENIED"
        assert (
            response.headers["www-authenticate"] == 'Bearer error="insufficient_scope"'
        )

        fallback = client.get(
            _CLUSTERS_PATH, headers={**headers, "X-Fixture-Key": "fixture-key"}
        )
        assert fallback.status_code == 200


def test_nonrotating_refresh_keeps_its_original_expiry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    elapsed = 0.0
    monkeypatch.setattr(oauth, "monotonic", lambda: elapsed)
    client = _user_client()
    original = _issue_user_token(client, "all-apis offline_access")

    elapsed = 299
    refreshed = client.post(
        _TOKEN_PATH,
        data={
            "grant_type": "refresh_token",
            "client_id": "user-app",
            "refresh_token": original["refresh_token"],
        },
    )

    assert refreshed.status_code == 200
    refreshed_body = refreshed.json()
    assert refreshed_body["refresh_token"] == original["refresh_token"]
    assert refreshed_body["access_token"] != original["access_token"]

    elapsed = 300
    expired = client.post(
        _TOKEN_PATH,
        data={
            "grant_type": "refresh_token",
            "client_id": "user-app",
            "refresh_token": original["refresh_token"],
        },
    )
    still_active = client.get(
        _CLUSTERS_PATH,
        headers={"Authorization": f"Bearer {refreshed_body['access_token']}"},
    )

    assert expired.status_code == 400
    assert expired.json()["error"] == "invalid_grant"
    assert still_active.status_code == 200


def test_rotating_refresh_tokens_expire_at_the_absolute_session_cutoff(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    elapsed = 0.0
    monkeypatch.setattr(oauth, "monotonic", lambda: elapsed)
    client = _user_client(rotate=True, absolute_ttl=600)
    issued = _issue_user_token(client, "all-apis offline_access")
    refresh_token = str(issued["refresh_token"])

    # Keep rotating just before each idle deadline until the absolute cap is
    # the deadline that expires the newest refresh token.
    for elapsed in (250, 549, 599):
        refreshed = client.post(
            _TOKEN_PATH,
            data={
                "grant_type": "refresh_token",
                "client_id": "user-app",
                "refresh_token": refresh_token,
            },
        )
        assert refreshed.status_code == 200
        successor = refreshed.json()["refresh_token"]
        assert successor != refresh_token
        refresh_token = successor

    elapsed = 600
    expired = client.post(
        _TOKEN_PATH,
        data={
            "grant_type": "refresh_token",
            "client_id": "user-app",
            "refresh_token": refresh_token,
        },
    )
    assert expired.status_code == 400
    assert expired.json()["error"] == "invalid_grant"


def test_refresh_token_replay_revokes_the_active_session_immediately(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    elapsed = 0.0
    monkeypatch.setattr(oauth, "monotonic", lambda: elapsed)
    client = _user_client(rotate=True, absolute_ttl=600)
    issued = _issue_user_token(client, "all-apis offline_access")
    original_refresh = str(issued["refresh_token"])

    elapsed = 250
    first = client.post(
        _TOKEN_PATH,
        data={
            "grant_type": "refresh_token",
            "client_id": "user-app",
            "refresh_token": original_refresh,
        },
    )
    assert first.status_code == 200
    active = first.json()
    active_workspace_request = client.get(
        _CLUSTERS_PATH,
        headers={"Authorization": f"Bearer {active['access_token']}"},
    )

    replay = client.post(
        _TOKEN_PATH,
        data={
            "grant_type": "refresh_token",
            "client_id": "user-app",
            "refresh_token": original_refresh,
        },
    )
    revoked = client.post(
        _TOKEN_PATH,
        data={
            "grant_type": "refresh_token",
            "client_id": "user-app",
            "refresh_token": active["refresh_token"],
        },
    )
    workspace_request = client.get(
        _CLUSTERS_PATH,
        headers={"Authorization": f"Bearer {active['access_token']}"},
    )

    assert replay.status_code == 400
    assert replay.json()["error"] == "invalid_grant"
    assert active_workspace_request.status_code == 200
    assert revoked.status_code == 400
    assert revoked.json()["error"] == "invalid_grant"
    assert workspace_request.status_code == 401


def test_authorization_rejects_unregistered_redirect_and_non_s256_pkce() -> None:
    client = _user_client()
    response = client.get(
        "/oidc/v1/authorize",
        params={
            "response_type": "code",
            "client_id": "user-app",
            "redirect_uri": "http://localhost:8020/other",
            "state": "state",
            "code_challenge": "a" * 43,
            "code_challenge_method": "plain",
        },
        follow_redirects=False,
    )

    assert response.status_code == 400
    assert response.json()["error"] == "invalid_request"
    assert "location" not in response.headers

    pkce_error = client.get(
        "/oidc/v1/authorize",
        params={
            "response_type": "code",
            "client_id": "user-app",
            "redirect_uri": "http://localhost:8020/callback",
            "state": "state",
            "code_challenge": "a" * 43,
            "code_challenge_method": "plain",
        },
        follow_redirects=False,
    )
    assert pkce_error.status_code == 302
    callback = pkce_error.headers["location"]
    assert "error=invalid_request" in callback
    assert "state=state" in callback
