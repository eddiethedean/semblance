"""Contract coverage for Databricks workspace OAuth endpoints."""

import pytest
from fastapi.testclient import TestClient

from semblance_databricks import (
    DatabricksMock,
    DatabricksMockConfig,
    OAuthClientCredentials,
    oauth,
)

_DISCOVERY_PATH = "/oidc/.well-known/oauth-authorization-server"
_TOKEN_PATH = "/oidc/v1/token"
_CLUSTERS_PATH = "/api/2.1/clusters/list"


def _client(*, root_path: str = "", ttl: int = 3600) -> TestClient:
    mock = DatabricksMock(
        DatabricksMockConfig(
            auth="strict",
            oauth_clients=(
                OAuthClientCredentials("service-principal", "service-secret"),
            ),
            oauth_access_token_ttl=ttl,
        )
    ).load_bundled_fixture()
    return TestClient(mock.as_fastapi(), root_path=root_path)


def test_workspace_oauth_discovery_describes_client_credentials() -> None:
    response = _client().get(_DISCOVERY_PATH)

    assert response.status_code == 200
    assert response.json() == {
        "issuer": "http://testserver/oidc",
        "token_endpoint": "http://testserver/oidc/v1/token",
        "grant_types_supported": ["client_credentials"],
        "token_endpoint_auth_methods_supported": [
            "client_secret_basic",
            "client_secret_post",
        ],
        "scopes_supported": ["all-apis"],
    }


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


def test_oauth_config_preserves_positional_error_rate() -> None:
    config = DatabricksMockConfig(42, "optional", (), 0.25)
    assert config.error_rate == 0.25
    assert config.oauth_clients == ()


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

    assert bad_client.status_code == 401
    assert bad_client.json()["error"] == "invalid_client"
    assert (
        bad_client.headers["www-authenticate"] == 'Basic realm="semblance-databricks"'
    )
    assert "wrong-secret" not in bad_client.text
    assert bad_scope.status_code == 400
    assert bad_scope.json()["error"] == "invalid_scope"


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
def test_workspace_token_endpoint_only_accepts_client_credentials(
    grant_type: str,
) -> None:
    response = _client().post(
        _TOKEN_PATH,
        auth=("service-principal", "service-secret"),
        data={"grant_type": grant_type},
    )
    assert response.status_code == 400
    assert response.json()["error"] == "unsupported_grant_type"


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
