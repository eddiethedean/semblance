from importlib.metadata import version

from fastapi.testclient import TestClient

from semblance_databricks import DatabricksMock


def test_compatibility_manifest() -> None:
    with TestClient(DatabricksMock().as_fastapi()) as client:
        r = client.get("/.well-known/semblance-databricks-compat.json")
    assert r.status_code == 200
    body = r.json()
    assert body["packageVersion"] == version("semblance-databricks")
    assert body["documentedAt"] == "2026-08-19"
    ids = {op["operationId"] for op in body["operations"]}
    assert "ListClusters" in ids
    assert "ExecuteStatement" in ids
    search = next(
        op for op in body["operations"] if op["operationId"] == "CurrentUserMe"
    )
    assert search["supportLevel"] == "representative"
    stub = next(
        op for op in body["operations"] if op["operationId"] == "PermanentDeleteCluster"
    )
    assert stub["supportLevel"] == "stub"
