import pytest
from fastapi.testclient import TestClient

from semblance_foundry import FoundryMock, FoundryMockConfig


def test_list_objects(client: TestClient) -> None:
    r = client.get("/api/v2/ontologies/acme/objects/Employee")
    assert r.status_code == 200
    data = r.json()["data"]
    assert len(data) == 4
    assert data[0]["employeeId"] == "1"
    assert data[0]["__primaryKey"] == "1"
    assert "__rid" in data[0]


def test_list_objects_pagination(client: TestClient) -> None:
    first = client.get("/api/v2/ontologies/acme/objects/Employee?pageSize=2")
    body = first.json()
    assert len(body["data"]) == 2
    token = body["nextPageToken"]
    second = client.get(
        f"/api/v2/ontologies/acme/objects/Employee?pageSize=2&pageToken={token}"
    )
    assert len(second.json()["data"]) == 2
    assert second.json().get("nextPageToken") in (None, "")
    ids = [row["employeeId"] for row in body["data"] + second.json()["data"]]
    assert ids == ["1", "2", "3", "4"]


def test_list_objects_select(client: TestClient) -> None:
    r = client.get(
        "/api/v2/ontologies/acme/objects/Employee",
        params=[("select", "name")],
    )
    row = r.json()["data"][0]
    assert "name" in row
    assert "employeeId" in row
    assert "officeId" not in row


def test_get_object(client: TestClient) -> None:
    r = client.get("/api/v2/ontologies/acme/objects/Employee/1")
    assert r.status_code == 200
    assert r.json()["name"] == "Ada Lovelace"


def test_get_object_missing(client: TestClient) -> None:
    r = client.get("/api/v2/ontologies/acme/objects/Employee/999")
    assert r.status_code == 404
    assert r.json()["errorName"] == "ObjectNotFound"


@pytest.mark.parametrize("field", ["default_page_size", "max_page_size"])
@pytest.mark.parametrize("invalid_size", [0, -1, True, 1.5])
def test_pagination_config_rejects_invalid_sizes(
    field: str, invalid_size: int | float
) -> None:
    with pytest.raises(ValueError, match=f"{field} must be a positive integer"):
        FoundryMockConfig(**{field: invalid_size})


@pytest.mark.parametrize("invalid_cap", [0, -1])
def test_pagination_rejects_mutated_invalid_cap(
    mock: FoundryMock, client: TestClient, invalid_cap: int
) -> None:
    mock.config.max_page_size = invalid_cap
    response = client.get("/api/v2/ontologies/acme/objects/Employee")

    assert response.status_code == 400
    assert response.json()["errorName"] == "InvalidPageSize"


def test_pagination_with_cap_of_one_reaches_last_page() -> None:
    mock = FoundryMock(FoundryMockConfig(max_page_size=1)).load_bundled_fixture()
    client = TestClient(mock.as_fastapi())
    url = "/api/v2/ontologies/acme/objects/Employee"
    records = []
    seen_tokens = set()
    params = {}
    for index in range(4):
        response = client.get(url, params=params)
        assert response.status_code == 200
        body = response.json()
        assert len(body["data"]) == 1
        records.append(body["data"][0]["employeeId"])
        token = body.get("nextPageToken")
        if index == 3:
            assert token is None
        else:
            assert token and token not in seen_tokens
            seen_tokens.add(token)
            params = {"pageToken": token}
    assert len(set(records)) == 4


def test_tampered_page_token(client: TestClient) -> None:
    r = client.get("/api/v2/ontologies/acme/objects/Employee?pageToken=not-a-token")
    assert r.status_code == 400
    assert r.json()["errorName"] == "InvalidPageToken"
