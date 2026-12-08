"""Pinned Databricks SDK OAuth M2M compatibility test."""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from semblance_databricks import DatabricksMockConfig, OAuthClientCredentials
from semblance_databricks import oauth as mock_oauth

pytest.importorskip("databricks.sdk")

CLIENT_ID = "test-databricks-service-principal"
CLIENT_SECRET = "local-test-secret"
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
