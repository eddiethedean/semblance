import pytest
from fastapi.testclient import TestClient

from semblance_foundry import FoundryMock


def test_search_eq(client: TestClient) -> None:
    r = client.post(
        "/api/v2/ontologies/acme/objects/Employee/search",
        json={"where": {"type": "eq", "field": "officeId", "value": "hq"}},
    )
    assert r.status_code == 200
    ids = {row["employeeId"] for row in r.json()["data"]}
    assert ids == {"1", "2"}


def test_search_and(client: TestClient) -> None:
    r = client.post(
        "/api/v2/ontologies/acme/objects/Employee/search",
        json={
            "where": {
                "type": "and",
                "value": [
                    {"type": "eq", "field": "officeId", "value": "hq"},
                    {"type": "eq", "field": "employeeId", "value": "1"},
                ],
            }
        },
    )
    assert r.status_code == 200
    assert [row["employeeId"] for row in r.json()["data"]] == ["1"]


def test_search_unsupported_filter(client: TestClient) -> None:
    r = client.post(
        "/api/v2/ontologies/acme/objects/Employee/search",
        json={"where": {"type": "or", "value": []}},
    )
    assert r.status_code == 400
    assert r.json()["errorName"] == "InvalidQuery"


def test_search_and_rejects_non_filter_clauses(client: TestClient) -> None:
    r = client.post(
        "/api/v2/ontologies/acme/objects/Employee/search",
        json={"where": {"type": "and", "value": ["not a clause"]}},
    )
    assert r.status_code == 400
    assert r.json()["errorName"] == "InvalidQuery"


def test_search_and_rejects_nested_non_filter_clauses(client: TestClient) -> None:
    r = client.post(
        "/api/v2/ontologies/acme/objects/Employee/search",
        json={"where": {"type": "and", "value": [{"type": "and", "value": [3]}]}},
    )
    assert r.status_code == 400
    assert r.json()["errorName"] == "InvalidQuery"


@pytest.mark.parametrize(
    "clause",
    [
        {},
        {"type": "or", "value": []},
        {"type": "and", "value": ""},
        {"type": "and", "value": [], "items": ["not a clause"]},
        {"type": "eq", "field": "officeId"},
        {"type": "eq", "value": "hq"},
    ],
)
def test_search_validates_and_clauses_after_a_nonmatching_clause(
    client: TestClient, clause: dict[str, object]
) -> None:
    r = client.post(
        "/api/v2/ontologies/acme/objects/Employee/search",
        json={
            "where": {
                "type": "and",
                "value": [
                    {"type": "eq", "field": "employeeId", "value": "no-match"},
                    clause,
                ],
            }
        },
    )
    assert r.status_code == 400
    assert r.json()["errorName"] == "InvalidQuery"


def test_search_validates_filters_on_an_empty_collection(
    client: TestClient, mock: FoundryMock
) -> None:
    mock.state.objects.clear()
    r = client.post(
        "/api/v2/ontologies/acme/objects/Employee/search",
        json={"where": {"type": "and", "value": ["not a clause"]}},
    )
    assert r.status_code == 400
    assert r.json()["errorName"] == "InvalidQuery"


@pytest.mark.parametrize("primary_clause", [{}, {"value": []}])
def test_search_accepts_nested_and_with_items_fallback(
    client: TestClient, primary_clause: dict[str, object]
) -> None:
    r = client.post(
        "/api/v2/ontologies/acme/objects/Employee/search",
        json={
            "where": {
                "type": "and",
                **primary_clause,
                "items": [
                    {"type": "and", "value": []},
                    {
                        "type": "and",
                        "value": [{"type": "eq", "field": "officeId", "value": "hq"}],
                    },
                ],
            }
        },
    )
    assert r.status_code == 200
    assert {row["employeeId"] for row in r.json()["data"]} == {"1", "2"}


def test_search_page_token_does_not_reuse_across_filters(client: TestClient) -> None:
    first = client.post(
        "/api/v2/ontologies/acme/objects/Employee/search",
        json={
            "pageSize": 1,
            "where": {"type": "eq", "field": "officeId", "value": "hq"},
        },
    )
    token = first.json().get("nextPageToken")
    assert token
    reused = client.post(
        "/api/v2/ontologies/acme/objects/Employee/search",
        json={
            "pageSize": 1,
            "pageToken": token,
            "where": {"type": "eq", "field": "officeId", "value": "other"},
        },
    )
    assert reused.status_code == 400
