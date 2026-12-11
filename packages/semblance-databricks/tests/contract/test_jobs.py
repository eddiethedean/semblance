import sys

import pytest
from fastapi.testclient import TestClient

from semblance_databricks import DatabricksMock


def test_list_jobs(client: TestClient) -> None:
    r = client.get("/api/2.2/jobs/list")
    assert r.status_code == 200
    jobs = r.json()["jobs"]
    assert len(jobs) >= 2
    assert "job_id" in jobs[0]
    assert "settings" in jobs[0]
    assert "created_time" in jobs[0]
    assert "creator_user_name" in jobs[0]


def test_get_job(client: TestClient) -> None:
    r = client.get("/api/2.2/jobs/get?job_id=1001")
    assert r.status_code == 200
    assert r.json()["settings"]["name"] == "nightly-etl"


def test_create_job(client: TestClient) -> None:
    r = client.post(
        "/api/2.2/jobs/create",
        json={
            "name": "adhoc",
            "timeout_seconds": 120,
            "tasks": [{"task_key": "t1", "notebook_task": {"notebook_path": "/n"}}],
        },
    )
    assert r.status_code == 200
    jid = r.json()["job_id"]
    assert jid != 1001
    leftover = client.get("/api/2.2/jobs/get?job_id=1001")
    assert leftover.json()["settings"]["name"] == "nightly-etl"
    got = client.get(f"/api/2.2/jobs/get?job_id={jid}")
    assert got.json()["settings"]["name"] == "adhoc"
    assert got.json()["settings"]["timeout_seconds"] == 120
    assert got.json()["settings"]["tasks"][0]["task_key"] == "t1"


def test_create_job_with_invalid_json_encoding_returns_400(client: TestClient) -> None:
    r = client.post(
        "/api/2.2/jobs/create",
        content=b"\xff",
        headers={"Content-Type": "application/json"},
    )
    assert r.status_code == 400
    assert r.json()["error_code"] == "INVALID_PARAMETER_VALUE"


def test_create_job_rejects_json_integer_over_digit_limit(
    client: TestClient, mock: DatabricksMock
) -> None:
    digit_limit = sys.get_int_max_str_digits()
    if digit_limit == 0:
        pytest.skip("Python's integer digit limit is disabled")
    prefix = b'{"timeout_seconds":'
    digits = digit_limit + 1
    if len(prefix) + digits + 1 > mock.config.max_json_body_bytes:
        pytest.skip("The request size limit is reached before the integer digit limit")
    initial_jobs = dict(mock.state.jobs)
    initial_revision = mock.state.revision

    response = client.post(
        "/api/2.2/jobs/create",
        content=prefix + b"9" * digits + b"}",
        headers={"Content-Type": "application/json"},
    )

    assert response.status_code == 400
    assert response.json() == {
        "error_code": "INVALID_PARAMETER_VALUE",
        "message": "Invalid JSON",
    }
    assert mock.state.jobs == initial_jobs
    assert mock.state.revision == initial_revision


def test_reset_job(client: TestClient) -> None:
    r = client.post(
        "/api/2.2/jobs/reset",
        json={"job_id": 1002, "new_settings": {"name": "renamed-job"}},
    )
    assert r.status_code == 200
    got = client.get("/api/2.2/jobs/get?job_id=1002")
    assert got.json()["settings"]["name"] == "renamed-job"


@pytest.mark.parametrize("settings_field", ["new_settings", "settings"])
@pytest.mark.parametrize("invalid_settings", [[], ["task"], False, 0, "", None])
def test_reset_job_rejects_non_object_settings(
    client: TestClient,
    mock: DatabricksMock,
    settings_field: str,
    invalid_settings: object,
) -> None:
    get_url = "/api/2.2/jobs/get?job_id=1002"
    original_job = client.get(get_url).json()
    original_revision = mock.state.revision

    response = client.post(
        "/api/2.2/jobs/reset",
        json={
            "job_id": 1002,
            "settings": {"name": "fallback"},
            settings_field: invalid_settings,
        },
    )

    assert response.status_code == 400
    assert response.json()["error_code"] == "INVALID_PARAMETER_VALUE"
    assert client.get(get_url).json() == original_job
    assert mock.state.revision == original_revision


@pytest.mark.parametrize("version", ["2.1", "2.2"])
def test_reset_job_requires_settings(
    client: TestClient, mock: DatabricksMock, version: str
) -> None:
    get_url = f"/api/{version}/jobs/get?job_id=1002"
    original = client.get(get_url)
    assert original.status_code == 200
    assert original.json()["settings"]
    original_revision = mock.state.revision

    response = client.post(f"/api/{version}/jobs/reset", json={"job_id": 1002})

    assert response.status_code == 400
    assert response.json()["error_code"] == "INVALID_PARAMETER_VALUE"
    assert client.get(get_url).json() == original.json()
    assert mock.state.revision == original_revision


def test_reset_job_prefers_explicit_empty_new_settings(client: TestClient) -> None:
    response = client.post(
        "/api/2.2/jobs/reset",
        json={"job_id": 1002, "new_settings": {}, "settings": {"name": "fallback"}},
    )

    assert response.status_code == 200
    assert client.get("/api/2.2/jobs/get?job_id=1002").json()["settings"] == {}


def test_delete_job(client: TestClient) -> None:
    created = client.post("/api/2.2/jobs/create", json={"name": "tmp"})
    jid = created.json()["job_id"]
    deleted = client.post("/api/2.2/jobs/delete", json={"job_id": jid})
    assert deleted.status_code == 200
    missing = client.get(f"/api/2.2/jobs/get?job_id={jid}")
    assert missing.status_code == 404


def test_jobs_21_alias(client: TestClient) -> None:
    r = client.get("/api/2.1/jobs/list")
    assert r.status_code == 200
    assert len(r.json()["jobs"]) >= 2
