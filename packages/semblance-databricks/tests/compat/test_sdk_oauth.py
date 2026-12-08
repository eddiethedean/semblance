"""Pinned Databricks SDK OAuth M2M compatibility test."""

from __future__ import annotations

import pytest

from semblance_databricks import OAuthClientCredentials

pytest.importorskip("databricks.sdk")

CLIENT_ID = "test-databricks-service-principal"
CLIENT_SECRET = "local-test-secret"


@pytest.mark.sdk
def test_workspace_client_uses_oauth_m2m(serve_databricks) -> None:
    from databricks.sdk import WorkspaceClient
    from databricks.sdk.config import Config

    hostname = serve_databricks(
        oauth_clients=(OAuthClientCredentials(CLIENT_ID, CLIENT_SECRET),)
    )
    config = Config(
        host=f"http://{hostname}",
        client_id=CLIENT_ID,
        client_secret=CLIENT_SECRET,
        auth_type="oauth-m2m",
        disable_async_token_refresh=True,
    )
    client = WorkspaceClient(config=config)

    clusters = list(client.clusters.list())

    assert [cluster.cluster_id for cluster in clusters] == [
        "0101-acme-0001",
        "0101-acme-0002",
        "0101-acme-0003",
        "0101-acme-0004",
    ]
