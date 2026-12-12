import pytest
from fastapi.testclient import TestClient

from semblance_databricks import DatabricksMock, DatabricksMockConfig


def test_get_run(client: TestClient) -> None:
    r = client.get("/api/2.2/jobs/runs/get?run_id=2001")
    assert r.status_code == 200
    body = r.json()
    assert body["run_id"] == 2001
    assert body["state"]["life_cycle_state"] == "TERMINATED"
    assert body["state"]["result_state"] == "SUCCESS"


def test_get_output(client: TestClient) -> None:
    r = client.get("/api/2.2/jobs/runs/get-output?run_id=2001")
    assert r.status_code == 200
    assert r.json()["notebook_output"]["result"] == "ok"


def test_submit_and_cancel() -> None:
    mock = DatabricksMock(DatabricksMockConfig(seed=42, clock="virtual"))
    mock.load_bundled_fixture()
    client = TestClient(mock.as_fastapi())
    submitted = client.post("/api/2.2/jobs/runs/submit", json={"job_id": 1001})
    assert submitted.status_code == 200
    rid = submitted.json()["run_id"]
    assert rid != 2001
    fixture = client.get("/api/2.2/jobs/runs/get?run_id=2001")
    assert fixture.json()["state"]["life_cycle_state"] == "TERMINATED"
    pending = client.get(f"/api/2.2/jobs/runs/get?run_id={rid}")
    assert pending.json()["state"]["life_cycle_state"] == "PENDING"
    mock.tick()
    running = client.get(f"/api/2.2/jobs/runs/get?run_id={rid}")
    assert running.json()["state"]["life_cycle_state"] == "RUNNING"
    canceled = client.post("/api/2.2/jobs/runs/cancel", json={"run_id": rid})
    assert canceled.status_code == 200
    mock.tick()
    done = client.get(f"/api/2.2/jobs/runs/get?run_id={rid}")
    assert done.json()["state"]["life_cycle_state"] == "TERMINATED"
    assert done.json()["state"]["result_state"] == "CANCELED"


def test_cancel_terminal_run_rejected(client: TestClient) -> None:
    r = client.post("/api/2.2/jobs/runs/cancel", json={"run_id": 2001})
    assert r.status_code == 400
    assert r.json()["error_code"] == "INVALID_STATE"


@pytest.mark.parametrize("version", ["2.1", "2.2"])
@pytest.mark.parametrize("use_fixture_job", [False, True])
def test_deleted_job_id_is_reserved_for_historical_run(
    client: TestClient, version: str, use_fixture_job: bool
) -> None:
    jobs_url = f"/api/{version}/jobs"
    if use_fixture_job:
        job_id = 1002
    else:
        created = client.post(f"{jobs_url}/create", json={"name": "original"})
        assert created.status_code == 200
        job_id = created.json()["job_id"]

    submitted = client.post(f"{jobs_url}/runs/submit", json={"job_id": job_id})
    assert submitted.status_code == 200
    run_params = {"run_id": submitted.json()["run_id"]}

    deleted = client.post(f"{jobs_url}/delete", json={"job_id": job_id})
    assert deleted.status_code == 200
    replacement = client.post(f"{jobs_url}/create", json={"name": "replacement"})
    assert replacement.status_code == 200
    assert replacement.json()["job_id"] > job_id

    historical = client.get(f"{jobs_url}/runs/get", params=run_params)
    assert historical.status_code == 200
    assert historical.json()["job_id"] == job_id
    original_job = client.get(f"{jobs_url}/get", params={"job_id": job_id})
    assert original_job.status_code == 404
