"""Pinned Databricks SDK OAuth M2M compatibility test."""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from semblance_databricks import DatabricksMockConfig, OAuthClientCredentials
from semblance_databricks import oauth as mock_oauth

pytest.importorskip("databricks.sdk")

CLIENT_ID = "test-databricks-service-principal"
CLIENT_SECRET = "local+test-secret"
CLUSTERS_PATH = "/api/2.1/clusters/list"
CLUSTER_IDS = [
    "0101-acme-0001",
    "0101-acme-0002",
    "0101-acme-0003",
    "0101-acme-0004",
]


@pytest.fixture
def workspace(serve_databricks, monkeypatch: pytest.MonkeyPatch, tmp_path):
    from databricks.sdk import WorkspaceClient
    from databricks.sdk.config import Config

    for name in (
        "DATABRICKS_TOKEN",
        "DATABRICKS_ACCOUNT_ID",
        "DATABRICKS_CONFIG_PROFILE",
    ):
        monkeypatch.delenv(name, raising=False)
    hostname = serve_databricks(
        DatabricksMockConfig(
            auth="strict",
            oauth_clients=(OAuthClientCredentials(CLIENT_ID, CLIENT_SECRET),),
        )
    )
    config = Config(
        host=f"http://{hostname}",
        client_id=CLIENT_ID,
        client_secret=CLIENT_SECRET,
        auth_type="oauth-m2m",
        disable_async_token_refresh=True,
        config_file=str(tmp_path / "databrickscfg"),
    )
    return WorkspaceClient(config=config)


@pytest.mark.sdk
def test_workspace_client_uses_oauth_m2m(workspace) -> None:
    assert [cluster.cluster_id for cluster in workspace.clusters.list()] == CLUSTER_IDS


@pytest.mark.sdk
def test_workspace_client_reacquires_expired_access_token(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    import requests
    from databricks.sdk import oauth as sdk_oauth

    elapsed = 0.0

    class SDKClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.now(tz) + timedelta(seconds=elapsed)

    # Advance only the two OAuth clocks. HTTP timeouts use real time.
    monkeypatch.setattr(mock_oauth, "monotonic", lambda: elapsed)
    monkeypatch.setattr(sdk_oauth, "datetime", SDKClock)
    workspace = request.getfixturevalue("workspace")
    assert [cluster.cluster_id for cluster in workspace.clusters.list()] == CLUSTER_IDS
    original = workspace.config.authenticate()["Authorization"]

    elapsed = 3601
    with requests.Session() as http:
        http.trust_env = False
        expired = http.get(
            f"{workspace.config.host}{CLUSTERS_PATH}",
            headers={"Authorization": original},
            timeout=5,
        )
    assert expired.status_code == 401

    assert [cluster.cluster_id for cluster in workspace.clusters.list()] == CLUSTER_IDS
    assert workspace.config.authenticate()["Authorization"] != original


@pytest.mark.sdk
def test_sdk_u2m_pkce_callback_refreshes_before_access_token_expiry(
    serve_databricks, monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    from urllib.parse import parse_qs, urlsplit

    import requests
    from databricks.sdk import WorkspaceClient
    from databricks.sdk.config import Config
    from databricks.sdk.oauth import OAuthClient, SessionCredentials

    elapsed = 0.0

    class SDKClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.now(tz) + timedelta(seconds=elapsed)

    monkeypatch.setattr(mock_oauth, "monotonic", lambda: elapsed)
    from databricks.sdk import oauth as sdk_oauth

    monkeypatch.setattr(sdk_oauth, "datetime", SDKClock)
    redirect_url = "http://localhost:8020/callback"
    hostname = serve_databricks(
        DatabricksMockConfig(
            auth="strict",
            oauth_clients=(
                OAuthClientCredentials(
                    CLIENT_ID,
                    redirect_uris=(redirect_url,),
                ),
            ),
            oauth_access_token_ttl=3600,
            oauth_refresh_token_ttl=10_000,
        )
    )
    host = f"http://{hostname}"
    oauth_client = OAuthClient.from_host(
        host,
        CLIENT_ID,
        redirect_url,
    )
    consent = oauth_client.initiate_consent()
    authorization_parameters = parse_qs(urlsplit(consent.authorization_url).query)
    assert authorization_parameters["scope"] == ["all-apis offline_access"]
    assert authorization_parameters["code_challenge_method"] == ["S256"]
    authorization = requests.get(
        consent.authorization_url, allow_redirects=False, timeout=5
    )
    assert authorization.status_code == 302
    callback = parse_qs(urlsplit(authorization.headers["location"]).query)
    assert callback["state"] == [consent.as_dict()["state"]]
    session: SessionCredentials = consent.exchange_callback_parameters(
        {name: values[0] for name, values in callback.items()}
    )
    original_token = session.token()
    assert original_token.access_token
    assert original_token.refresh_token

    config = Config(
        host=host,
        credentials_provider=session,
        disable_async_token_refresh=True,
        config_file=str(tmp_path / "databrickscfg"),
    )
    workspace = WorkspaceClient(config=config)
    assert [cluster.cluster_id for cluster in workspace.clusters.list()] == CLUSTER_IDS

    # The Databricks SDK refreshes 40 seconds before expiry. At 30 seconds
    # remaining, the previous bearer must still work while the SDK refreshes.
    elapsed = 3570
    with requests.Session() as http:
        http.trust_env = False
        active = http.get(
            f"{host}{CLUSTERS_PATH}",
            headers={"Authorization": f"Bearer {original_token.access_token}"},
            timeout=5,
        )
    assert active.status_code == 200

    assert [cluster.cluster_id for cluster in workspace.clusters.list()] == CLUSTER_IDS
    refreshed_token = session.token()
    assert refreshed_token.access_token != original_token.access_token
    assert refreshed_token.refresh_token == original_token.refresh_token
