import pytest
from fastapi.testclient import TestClient


def test_install_uninstall(client: TestClient) -> None:
    inst = client.post(
        "/api/2.0/libraries/install",
        json={
            "cluster_id": "0101-acme-0001",
            "libraries": [{"pypi": {"package": "pandas"}}],
        },
    )
    assert inst.status_code == 200
    listed = client.get("/api/2.1/clusters/get?cluster_id=0101-acme-0001")
    assert listed.json()["libraries"] == [{"pypi": {"package": "pandas"}}]
    uninst = client.post(
        "/api/2.0/libraries/uninstall",
        json={
            "cluster_id": "0101-acme-0001",
            "libraries": [{"pypi": {"package": "pandas"}}],
        },
    )
    assert uninst.status_code == 200
    cleared = client.get("/api/2.1/clusters/get?cluster_id=0101-acme-0001")
    assert cleared.json()["libraries"] == []


@pytest.mark.parametrize("operation", ["install", "uninstall"])
@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"libraries": None},
        {"libraries": False},
        {"libraries": True},
        {"libraries": 1},
        {"libraries": "pandas"},
        {"libraries": {"pypi": {"package": "pandas"}}},
        {"libraries": [{"pypi": {"package": "pandas"}}, None]},
    ],
)
def test_rejects_invalid_library_lists(
    client: TestClient, operation: str, payload: dict[str, object]
) -> None:
    cluster = {"cluster_id": "0101-acme-0001"}
    libraries = [{"pypi": {"package": "pandas"}}]
    installed = client.post(
        "/api/2.0/libraries/install", json={**cluster, "libraries": libraries}
    )
    assert installed.status_code == 200

    response = client.post(
        f"/api/2.0/libraries/{operation}", json={**cluster, **payload}
    )

    assert response.status_code == 400
    assert response.json() == {
        "error_code": "INVALID_PARAMETER_VALUE",
        "message": "libraries must be an array of objects",
    }
    current = client.get("/api/2.1/clusters/get", params=cluster)
    assert current.status_code == 200
    assert current.json()["libraries"] == libraries


@pytest.mark.parametrize("operation", ["install", "uninstall"])
def test_accepts_explicit_empty_library_list(
    client: TestClient, operation: str
) -> None:
    cluster = {"cluster_id": "0101-acme-0001"}
    libraries = [{"pypi": {"package": "pandas"}}]
    installed = client.post(
        "/api/2.0/libraries/install", json={**cluster, "libraries": libraries}
    )
    assert installed.status_code == 200

    response = client.post(
        f"/api/2.0/libraries/{operation}", json={**cluster, "libraries": []}
    )

    assert response.status_code == 200
    current = client.get("/api/2.1/clusters/get", params=cluster)
    assert current.status_code == 200
    assert current.json()["libraries"] == (libraries if operation == "install" else [])
