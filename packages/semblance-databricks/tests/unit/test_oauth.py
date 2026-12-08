"""Contract coverage for Databricks workspace OAuth endpoints."""

from fastapi.testclient import TestClient

from semblance_databricks import (
    DatabricksMock,
    DatabricksMockConfig,
    OAuthClientCredentials,
)


def _client() -> TestClient:
    mock = DatabricksMock(
        DatabricksMockConfig(
            auth="strict",
            oauth_clients=(
                OAuthClientCredentials(
                    "service-principal",
                    "service-secret",
                    ("all-apis", "clusters:read"),
                ),
            ),
        )
    ).load_bundled_fixture()
    return TestClient(mock.as_fastapi())


def test_workspace_oauth_discovery_describes_client_credentials() -> None:
    response = _client().get("/oidc/.well-known/oauth-authorization-server")

    assert response.status_code == 200
    assert response.json() == {
        "issuer": "http://testserver/oidc",
        "token_endpoint": "http://testserver/oidc/v1/token",
        "grant_types_supported": ["client_credentials"],
        "token_endpoint_auth_methods_supported": [
            "client_secret_basic",
            "client_secret_post",
        ],
        "scopes_supported": ["all-apis", "clusters:read"],
    }


def test_client_credentials_basic_issues_strict_workspace_token() -> None:
    client = _client()
    response = client.post(
        "/oidc/v1/token",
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
            "/api/2.1/clusters/list",
            headers={"Authorization": f"Bearer {body['access_token']}"},
        ).status_code
        == 200
    )


def test_client_credentials_form_auth_can_request_narrow_scope() -> None:
    client = _client()
    response = client.post(
        "/oidc/v1/token",
        data={
            "grant_type": "client_credentials",
            "client_id": "service-principal",
            "client_secret": "service-secret",
            "scope": "clusters:read",
        },
    )

    assert response.status_code == 200
    assert response.json()["scope"] == "clusters:read"


def test_client_credentials_rejects_bad_secret_and_unapproved_scope() -> None:
    client = _client()
    bad_client = client.post(
        "/oidc/v1/token",
        auth=("service-principal", "wrong-secret"),
        data={"grant_type": "client_credentials", "scope": "all-apis"},
    )
    bad_scope = client.post(
        "/oidc/v1/token",
        auth=("service-principal", "service-secret"),
        data={"grant_type": "client_credentials", "scope": "sql"},
    )

    assert bad_client.status_code == 401
    assert bad_client.json()["error"] == "invalid_client"
    assert "wrong-secret" not in bad_client.text
    assert bad_scope.status_code == 400
    assert bad_scope.json()["error"] == "invalid_scope"
