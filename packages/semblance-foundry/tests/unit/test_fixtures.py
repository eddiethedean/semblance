import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from semblance_foundry import FoundryMock
from semblance_foundry.fixtures.loaders import (
    apply_fixture,
    load_fixture_file,
    parse_fixture,
)
from semblance_foundry.state import FoundryState


def test_rejects_unknown_fields() -> None:
    with pytest.raises(Exception):
        parse_fixture({"version": 1, "ontologies": [], "nope": True})


def test_rejects_duplicate_primary_key(tmp_path: Path) -> None:
    path = tmp_path / "dup.yaml"
    path.write_text(
        """
version: 1
ontologies:
  - apiName: acme
    objectTypes:
      - apiName: Employee
        primaryKey: employeeId
        objects:
          - employeeId: "1"
            name: A
          - employeeId: "1"
            name: B
""",
        encoding="utf-8",
    )
    doc = load_fixture_file(path)
    state = FoundryState(seed=1)
    with pytest.raises(ValueError, match="Duplicate primary key"):
        apply_fixture(doc, state)


@pytest.mark.parametrize(
    "invalid_object", [{}, {"employeeId": None}, {"employeeId": ""}]
)
def test_add_objects_rejects_invalid_primary_keys_atomically(
    invalid_object: dict[str, str | None],
) -> None:
    foundry = FoundryMock().load_bundled_fixture()
    state = foundry.state
    previous_objects = state.objects.copy()
    previous_revision = state.revision

    with pytest.raises(ValueError, match="Object missing primary key 'employeeId'"):
        foundry.ontologies.add_objects(
            "acme", "Employee", [{"employeeId": "new"}, invalid_object]
        )

    assert state.objects == previous_objects
    assert state.revision == previous_revision


@pytest.mark.parametrize("load_from_fixture", [False, True])
def test_object_keys_preserve_zero_and_literal_none(
    tmp_path: Path, load_from_fixture: bool
) -> None:
    objects: list[dict[str, int | str | None]] = [
        {"employeeId": 0},
        {"employeeId": "None"},
    ]
    foundry = FoundryMock()
    if load_from_fixture:
        foundry.load_fixture(_write_employee_fixture(tmp_path, objects))
    else:
        foundry.load_bundled_fixture()
        foundry.ontologies.add_objects("acme", "Employee", objects)

    client = TestClient(foundry.as_fastapi())
    for key in (0, "None"):
        response = client.get(f"/api/v2/ontologies/acme/objects/Employee/{key}")
        assert response.status_code == 200
        assert response.json()["__primaryKey"] == str(key)
        assert response.json()["employeeId"] == key


def _write_employee_fixture(
    directory: Path, objects: list[dict[str, int | str | None]]
) -> Path:
    path = directory / "employees.json"
    path.write_text(
        json.dumps(
            {
                "version": 1,
                "ontologies": [
                    {
                        "apiName": "acme",
                        "objectTypes": [
                            {
                                "apiName": "Employee",
                                "primaryKey": "employeeId",
                                "objects": objects,
                            }
                        ],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    return path


@pytest.mark.parametrize(
    "invalid_object", [{}, {"employeeId": None}, {"employeeId": ""}]
)
def test_load_fixture_rejects_invalid_primary_key(
    tmp_path: Path, invalid_object: dict[str, int | str | None]
) -> None:
    foundry = FoundryMock().load_bundled_fixture()
    previous_state = foundry.state

    with pytest.raises(ValueError, match="Object missing primary key 'employeeId'"):
        foundry.load_fixture(_write_employee_fixture(tmp_path, [invalid_object]))

    assert foundry.state is previous_state


def test_rejects_wrong_version() -> None:
    with pytest.raises(Exception):
        parse_fixture({"version": 2, "ontologies": []})


def test_load_bundled_fixture() -> None:
    foundry = FoundryMock()
    foundry.load_bundled_fixture()
    assert "acme" in foundry.state.ontologies
    with pytest.raises(ValueError, match="unknown bundled fixture"):
        foundry.load_bundled_fixture("nope")


def test_failed_reload_preserves_state_callbacks_and_mutation_facade(
    tmp_path: Path,
) -> None:
    foundry = FoundryMock().load_bundled_fixture()

    def callback(*_: object) -> dict[str, int]:
        return {"value": 1}

    foundry.register_query("query", callback)
    old_state = foundry.state
    old_ontologies = foundry.ontologies

    with pytest.raises(FileNotFoundError):
        foundry.load_fixture(tmp_path / "missing.yaml")

    assert foundry.state is old_state
    assert foundry.ontologies is old_ontologies
    assert foundry.state.ontologies
    assert foundry.state.query_callbacks["query"] is callback

    invalid = tmp_path / "invalid.yaml"
    invalid.write_text("version: 1\nontologies: [invalid]\n", encoding="utf-8")
    with pytest.raises(Exception):
        foundry.load_fixture(invalid)

    assert foundry.state is old_state
    assert foundry.ontologies is old_ontologies
    assert foundry.state.ontologies

    invalid_link = tmp_path / "invalid-link.yaml"
    invalid_link.write_text(
        """
version: 1
ontologies:
  - apiName: partial
    linkTypes:
      - apiName: broken
        from: Missing
        to: AlsoMissing
""",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="not defined"):
        foundry.load_fixture(invalid_link)

    assert foundry.state is old_state
    assert foundry.ontologies is old_ontologies
    assert "partial" not in foundry.state.ontologies

    foundry.ontologies.add_objects(
        "acme", "Employee", [{"employeeId": "added", "name": "Added"}]
    )
    assert foundry.state.get_object("acme", "Employee", "added") is not None


def test_successful_reload_keeps_retained_mutation_facade_live() -> None:
    foundry = FoundryMock().load_bundled_fixture()
    mutations = foundry.ontologies
    client = TestClient(foundry.as_fastapi())

    foundry.load_bundled_fixture()
    mutations.add_objects(
        "acme", "Employee", [{"employeeId": "after-reload", "name": "Live"}]
    )

    response = client.get("/api/v2/ontologies/acme/objects/Employee/after-reload")
    assert response.status_code == 200


@pytest.mark.parametrize("clear_before_reload", [False, True])
def test_reload_invalidates_object_page_tokens(
    tmp_path: Path, clear_before_reload: bool
) -> None:
    mock = FoundryMock().load_fixture(
        _write_employee_fixture(tmp_path, [{"employeeId": "1"}, {"employeeId": "2"}])
    )
    with TestClient(mock.as_fastapi()) as client:
        url = "/api/v2/ontologies/acme/objects/Employee"
        first = client.get(url, params={"pageSize": 1})
        assert first.status_code == 200
        token = first.json()["nextPageToken"]

        invalid = _write_employee_fixture(
            tmp_path, [{"employeeId": "7"}, {"employeeId": "7"}]
        )
        with pytest.raises(ValueError, match="Duplicate primary key"):
            mock.load_fixture(invalid)
        second = client.get(url, params={"pageSize": 1, "pageToken": token})
        assert second.status_code == 200
        assert [obj["employeeId"] for obj in second.json()["data"]] == ["2"]

        if clear_before_reload:
            mock.state.clear()
        mock.load_fixture(
            _write_employee_fixture(
                tmp_path, [{"employeeId": "7"}, {"employeeId": "8"}]
            )
        )
        stale = client.get(url, params={"pageSize": 1, "pageToken": token})
        assert stale.status_code == 400
        assert stale.json()["errorName"] == "InvalidPageToken"
        fresh = client.get(url, params={"pageSize": 1})
        assert fresh.status_code == 200
        assert [obj["employeeId"] for obj in fresh.json()["data"]] == ["7"]
