import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from semblance_databricks import DatabricksMock
from semblance_databricks.fixtures.loaders import (
    apply_fixture,
    load_fixture_file,
    parse_fixture,
)
from semblance_databricks.state import DatabricksState


def test_acme_loads() -> None:
    from semblance_databricks.fixtures.loaders import bundled_acme_path

    doc = load_fixture_file(bundled_acme_path())
    state = DatabricksState(seed=42)
    apply_fixture(doc, state)
    assert len(state.clusters) >= 4
    assert len(state.jobs) >= 2
    assert "2001" in state.runs


def test_extra_fields_rejected() -> None:
    with pytest.raises(Exception):
        parse_fixture({"version": 1, "unknown": True})


def test_dangling_job_ref() -> None:
    doc = parse_fixture(
        {
            "version": 1,
            "runs": [{"run_id": "9", "job_id": "missing", "run_name": "x"}],
        }
    )
    with pytest.raises(ValueError, match="Dangling"):
        apply_fixture(doc, DatabricksState())


def test_duplicate_job_id() -> None:
    doc = parse_fixture(
        {
            "version": 1,
            "jobs": [
                {"job_id": "1", "name": "a"},
                {"job_id": "1", "name": "b"},
            ],
        }
    )
    with pytest.raises(ValueError, match="Duplicate"):
        apply_fixture(doc, DatabricksState())


def test_json_fixture(tmp_path: Path) -> None:
    path = tmp_path / "fix.json"
    path.write_text('{"version": 1, "clusters": []}', encoding="utf-8")
    doc = load_fixture_file(path)
    assert doc.version == 1


def test_failed_reload_preserves_state_and_callbacks(tmp_path: Path) -> None:
    mock = DatabricksMock().load_bundled_fixture()

    def callback(*_: object) -> dict[str, list[list[str]]]:
        return {"data_array": [["ok"]]}

    mock.register_statement("select 1", callback)
    old_state = mock.state

    with pytest.raises(FileNotFoundError):
        mock.load_fixture(tmp_path / "missing.yaml")

    assert mock.state is old_state
    assert mock.state.jobs
    assert mock.state.statement_callbacks["select 1"] is callback

    invalid = tmp_path / "invalid.yaml"
    invalid.write_text("version: 1\njobs: [invalid]\n", encoding="utf-8")
    with pytest.raises(Exception):
        mock.load_fixture(invalid)

    assert mock.state is old_state
    assert mock.state.jobs

    partially_applied = tmp_path / "duplicate-jobs.yaml"
    partially_applied.write_text(
        """
version: 1
jobs:
  - job_id: duplicate
    name: first
  - job_id: duplicate
    name: second
""",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="Duplicate job_id"):
        mock.load_fixture(partially_applied)

    assert mock.state is old_state
    assert mock.state.jobs
    assert "duplicate" not in mock.state.jobs


def test_successful_reload_preserves_custom_user() -> None:
    mock = DatabricksMock().load_bundled_fixture()
    mock.state.user["userName"] = "custom@example.com"
    client = TestClient(mock.as_fastapi())

    mock.load_bundled_fixture()

    response = client.get("/api/2.0/preview/scim/v2/Me")
    assert response.json()["userName"] == "custom@example.com"


@pytest.mark.parametrize("clear_before_reload", [False, True])
def test_reload_invalidates_job_page_tokens(
    tmp_path: Path, clear_before_reload: bool
) -> None:
    fixture = tmp_path / "jobs.json"

    def write_jobs(*ids: str) -> None:
        jobs = [{"job_id": job_id, "name": job_id} for job_id in ids]
        fixture.write_text(json.dumps({"version": 1, "jobs": jobs}), encoding="utf-8")

    write_jobs("1", "2")
    mock = DatabricksMock().load_fixture(fixture)
    with TestClient(mock.as_fastapi()) as client:
        url = "/api/2.2/jobs/list"
        first = client.get(url, params={"limit": 1})
        assert first.status_code == 200
        token = first.json()["next_page_token"]

        write_jobs("7", "7")
        with pytest.raises(ValueError, match="Duplicate job_id"):
            mock.load_fixture(fixture)
        second = client.get(url, params={"limit": 1, "page_token": token})
        assert second.status_code == 200
        assert [job["job_id"] for job in second.json()["jobs"]] == [2]

        if clear_before_reload:
            mock.state.clear()
        write_jobs("7", "8")
        mock.load_fixture(fixture)
        stale = client.get(url, params={"limit": 1, "page_token": token})
        assert stale.status_code == 400
        assert stale.json()["error_code"] == "INVALID_PARAMETER_VALUE"
        fresh = client.get(url, params={"limit": 1})
        assert fresh.status_code == 200
        assert [job["job_id"] for job in fresh.json()["jobs"]] == [7]


@pytest.mark.parametrize(
    ("service", "resource", "url", "id_field", "name_field", "size_field"),
    [
        ("jobs", "jobs", "/api/2.2/jobs/list", "job_id", "name", "limit"),
        (
            "clusters",
            "clusters",
            "/api/2.1/clusters/list",
            "cluster_id",
            "cluster_name",
            "page_size",
        ),
        ("dbsql", "warehouses", "/api/2.0/sql/warehouses", "id", "name", "page_size"),
    ],
)
def test_in_flight_listing_uses_its_own_fixture_revision(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    service: str,
    resource: str,
    url: str,
    id_field: str,
    name_field: str,
    size_field: str,
) -> None:
    fixture = tmp_path / "listing.json"

    def write_fixture(*ids: str) -> None:
        rows = [{id_field: row_id, name_field: row_id} for row_id in ids]
        fixture.write_text(json.dumps({"version": 1, resource: rows}), encoding="utf-8")

    write_fixture("1", "2")
    mock = DatabricksMock().load_fixture(fixture)
    original = mock.state
    write_fixture("7", "8")

    def reload_during_listing(*args: object) -> bool:
        if mock.state is original:
            mock.load_fixture(fixture)
        return True

    monkeypatch.setattr(
        f"semblance_databricks.services.{service}.routes.workspace_visible",
        reload_during_listing,
    )
    with TestClient(mock.as_fastapi()) as client:
        first = client.get(url, params={size_field: 1})
        assert first.status_code == 200
        assert [str(row[id_field]) for row in first.json()[resource]] == ["1"]
        assert mock.state is not original

        token = first.json()["next_page_token"]
        stale = client.get(url, params={size_field: 1, "page_token": token})
        assert stale.status_code == 400
        assert stale.json()["message"] == "Invalid page token"

        fresh = client.get(url, params={size_field: 1})
        assert fresh.status_code == 200
        assert [str(row[id_field]) for row in fresh.json()[resource]] == ["7"]
