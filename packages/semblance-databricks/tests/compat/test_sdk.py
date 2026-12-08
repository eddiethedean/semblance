"""Optional databricks-sdk compatibility tests. Skipped unless installed."""

from __future__ import annotations

import pytest

from semblance_databricks import DatabricksMockConfig, TokenGrant

pytest.importorskip("databricks.sdk")


@pytest.mark.sdk
def test_sdk_lists_clusters(serve_databricks, tmp_path) -> None:
    from databricks.sdk import WorkspaceClient

    token = "local-static-token"
    hostname = serve_databricks(
        DatabricksMockConfig(auth="strict", tokens=(TokenGrant(token),))
    )
    workspace = WorkspaceClient(
        host=f"http://{hostname}",
        token=token,
        auth_type="pat",
        config_file=str(tmp_path / "databrickscfg"),
    )
    assert len(list(workspace.clusters.list())) == 4
