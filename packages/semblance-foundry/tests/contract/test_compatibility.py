from importlib.metadata import version

from fastapi.testclient import TestClient

from semblance_foundry import FoundryMock


def test_compatibility_manifest() -> None:
    with TestClient(FoundryMock().as_fastapi()) as client:
        r = client.get("/.well-known/foundry-mock-compatibility.json")
    assert r.status_code == 200
    body = r.json()
    assert body["packageVersion"] == version("semblance-foundry")
    assert body["documentedAt"] == "2026-08-18"
    ids = {op["operationId"] for op in body["operations"]}
    assert "ListOntologies" in ids
    assert "SearchObjects" in ids
    search = next(
        op for op in body["operations"] if op["operationId"] == "SearchObjects"
    )
    assert search["supportLevel"] == "representative"
    apply = next(op for op in body["operations"] if op["operationId"] == "ApplyAction")
    assert apply["supportLevel"] == "unsupported"
