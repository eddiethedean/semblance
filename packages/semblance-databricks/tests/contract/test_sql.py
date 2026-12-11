import pytest
from fastapi.testclient import TestClient

from semblance_databricks import DatabricksMock, DatabricksMockConfig


def test_execute_statement(client: TestClient) -> None:
    r = client.post(
        "/api/2.0/sql/statements",
        json={"warehouse_id": "wh-acme", "statement": "SELECT 1"},
    )
    assert r.status_code == 200
    body = r.json()
    assert body["status"]["state"] == "SUCCEEDED"
    assert body["result"]["data_array"] == [["ok"]]
    sid = body["statement_id"]
    got = client.get(f"/api/2.0/sql/statements/{sid}")
    assert got.status_code == 200


def test_get_statement(client: TestClient) -> None:
    created = client.post(
        "/api/2.0/sql/statements",
        json={"warehouse_id": "wh-acme", "statement": "SELECT 1"},
    )
    sid = created.json()["statement_id"]
    r = client.get(f"/api/2.0/sql/statements/{sid}")
    assert r.status_code == 200
    assert r.json()["statement_id"] == sid


def test_statement_callback() -> None:
    mock = DatabricksMock(DatabricksMockConfig(seed=42))
    mock.load_bundled_fixture()
    mock.register_statement(
        "SELECT n",
        lambda body, state: {"chunks": [[["a"]], [["b"]]], "data_array": [["unused"]]},
    )
    client = TestClient(mock.as_fastapi())
    r = client.post(
        "/api/2.0/sql/statements",
        json={"warehouse_id": "wh-acme", "statement": "SELECT n"},
    )
    assert r.status_code == 200
    body = r.json()
    assert body["manifest"]["total_chunk_count"] == 2
    assert body["manifest"]["total_row_count"] == 2
    assert body["result"]["data_array"] == [["a"]]
    assert body["result"]["next_chunk_internal"] == 1

    second = client.get(
        f"/api/2.0/sql/statements/{body['statement_id']}", params={"chunk_index": 1}
    )
    assert second.status_code == 200
    assert second.json()["result"] == {
        "chunk_index": 1,
        "row_count": 1,
        "data_array": [["b"]],
    }


@pytest.mark.parametrize("rows", [[["a", "b"], ["c", "d"]], [["a", None]], []])
def test_statement_callback_data_array(rows: list[list[str | None]]) -> None:
    mock = DatabricksMock().load_bundled_fixture()
    mock.register_statement("SELECT n", lambda body, state: {"data_array": rows})
    client = TestClient(mock.as_fastapi())

    response = client.post(
        "/api/2.0/sql/statements",
        json={"warehouse_id": "wh-acme", "statement": "SELECT n"},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["manifest"] == {
        "format": "JSON_ARRAY",
        "total_chunk_count": int(bool(rows)),
        "total_row_count": len(rows),
    }
    assert body["result"] == {
        "chunk_index": 0,
        "row_count": len(rows),
        "data_array": rows,
    }
    fetched = client.get(f"/api/2.0/sql/statements/{body['statement_id']}")
    assert fetched.status_code == 200
    assert fetched.json() == body


@pytest.mark.parametrize("result_key", ["data_array", "chunks"])
def test_statement_callback_stores_snapshot(result_key: str) -> None:
    mock = DatabricksMock().load_bundled_fixture()
    cell = {"value": "original"}
    rows = [[cell]]
    result = rows if result_key == "data_array" else [rows]
    mock.register_statement("SELECT n", lambda body, state: {result_key: result})
    client = TestClient(mock.as_fastapi())

    response = client.post(
        "/api/2.0/sql/statements",
        json={"warehouse_id": "wh-acme", "statement": "SELECT n"},
    )
    assert response.status_code == 200
    body = response.json()

    cell["value"] = "updated"
    rows.append([{"value": "new"}])

    fetched = client.get(f"/api/2.0/sql/statements/{body['statement_id']}")
    assert fetched.status_code == 200
    assert fetched.json() == body


@pytest.mark.parametrize(
    "payload",
    [None, {}, {"data_array": None}, {"data_array": [["a"], "b"]}, {"chunks": [["a"]]}],
)
def test_statement_callback_rejects_malformed_results(payload: object) -> None:
    mock = DatabricksMock().load_bundled_fixture()
    mock.register_statement("SELECT n", lambda body, state: payload)
    client = TestClient(mock.as_fastapi())
    statements = mock.state.statements.copy()
    revision = mock.state.revision

    response = client.post(
        "/api/2.0/sql/statements",
        json={"warehouse_id": "wh-acme", "statement": "SELECT n"},
    )

    assert response.status_code == 500
    assert response.json()["error_code"] == "INTERNAL_ERROR"
    assert mock.state.statements == statements
    assert mock.state.revision == revision


def test_execute_requires_warehouse(client: TestClient) -> None:
    r = client.post("/api/2.0/sql/statements", json={"statement": "SELECT 1"})
    assert r.status_code == 400
    assert r.json()["error_code"] == "INVALID_PARAMETER_VALUE"
