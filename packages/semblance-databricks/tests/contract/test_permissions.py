import pytest
from fastapi.testclient import TestClient

from semblance_databricks import DatabricksMock

_JOB_PERMISSIONS = "/api/2.0/permissions/jobs/1001"


def test_get_permissions(client: TestClient) -> None:
    r = client.get(_JOB_PERMISSIONS)
    assert r.status_code == 200
    assert r.json()["object_type"] == "job"


def test_empty_or_invalid_patch_body_keeps_acl_and_revision(
    client: TestClient, mock: DatabricksMock
) -> None:
    before = client.get(_JOB_PERMISSIONS).json()
    revision = mock.state.revision
    for body in ({}, {"access_control_list": []}):
        response = client.patch(_JOB_PERMISSIONS, json=body)
        assert response.status_code == 200
        assert response.json() == before
    for body in ({"access_control_list": None}, {"unexpected": []}):
        response = client.patch(_JOB_PERMISSIONS, json=body)
        assert response.status_code == 400
        assert response.json()["error_code"] == "INVALID_PARAMETER_VALUE"
    assert client.get(_JOB_PERMISSIONS).json() == before
    assert mock.state.revision == revision


def test_patch_permissions(client: TestClient) -> None:
    before = client.get(_JOB_PERMISSIONS).json()["access_control_list"]
    r = client.patch(
        _JOB_PERMISSIONS,
        json={
            "access_control_list": [
                {
                    "user_name": "other@acme.example",
                    "all_permissions": [{"permission_level": "CAN_VIEW"}],
                }
            ]
        },
    )
    assert r.status_code == 200
    assert r.json()["access_control_list"] == [
        *before,
        {
            "user_name": "other@acme.example",
            "all_permissions": [{"permission_level": "CAN_VIEW"}],
        },
    ]


def test_patch_distinguishes_principal_types_and_preserves_inherited_grants(
    client: TestClient, mock: DatabricksMock
) -> None:
    inherited = {
        "permission_level": "CAN_VIEW",
        "inherited": True,
        "inherited_from_object": ["/jobs/"],
    }
    owner = client.get(_JOB_PERMISSIONS).json()["access_control_list"][0]
    mock.state.permissions[("jobs", "1001")]["access_control_list"].extend(
        [
            {
                "user_name": "shared",
                "display_name": "Shared user",
                "all_permissions": [{"permission_level": "CAN_MANAGE"}, inherited],
            },
            {"group_name": "shared", "permission_level": "CAN_MANAGE"},
        ]
    )
    patch = {
        "access_control_list": [
            {"user_name": "shared", "permission_level": "CAN_MANAGE_RUN"},
            {"group_name": "shared", "permission_level": "CAN_VIEW"},
            {"service_principal_name": "shared", "permission_level": "CAN_MANAGE"},
        ]
    }
    revision = mock.state.revision
    updated = client.patch(_JOB_PERMISSIONS, json=patch)
    assert updated.status_code == 200
    assert updated.json()["access_control_list"] == [
        owner,
        {
            "user_name": "shared",
            "display_name": "Shared user",
            "all_permissions": [{"permission_level": "CAN_MANAGE_RUN"}, inherited],
        },
        {"group_name": "shared", "all_permissions": [{"permission_level": "CAN_VIEW"}]},
        {
            "service_principal_name": "shared",
            "all_permissions": [{"permission_level": "CAN_MANAGE"}],
        },
    ]
    assert client.get(_JOB_PERMISSIONS).json() == updated.json()
    assert mock.state.revision == revision + 1
    assert client.patch(_JOB_PERMISSIONS, json=patch).json() == updated.json()
    assert mock.state.revision == revision + 1


@pytest.mark.parametrize(
    "entry",
    [
        "reader",
        {"permission_level": "CAN_VIEW"},
        {"user_name": " ", "permission_level": "CAN_VIEW"},
        {"user_name": "reader", "group_name": "team", "permission_level": "CAN_VIEW"},
        {"user_name": "reader", "permission_level": "CAN_RESTART"},
        {"user_name": "reader", "permission_level": []},
        {"group_name": "team", "permission_level": "IS_OWNER"},
        {
            "user_name": "reader",
            "all_permissions": [{"permission_level": "CAN_VIEW", "inherited": True}],
        },
        {"user_name": "first", "permission_level": "CAN_MANAGE_RUN"},
    ],
)
def test_invalid_patch_keeps_acl_and_revision(
    client: TestClient, mock: DatabricksMock, entry: object
) -> None:
    before = client.get(_JOB_PERMISSIONS).json()
    revision = mock.state.revision
    response = client.patch(
        _JOB_PERMISSIONS,
        json={
            "access_control_list": [
                {"user_name": "first", "permission_level": "CAN_VIEW"},
                entry,
            ]
        },
    )
    assert response.status_code == 400
    assert response.json()["error_code"] == "INVALID_PARAMETER_VALUE"
    assert client.get(_JOB_PERMISSIONS).json() == before
    assert mock.state.revision == revision


@pytest.mark.parametrize(
    ("object_type", "valid_level", "invalid_level"),
    [
        ("clusters", "CAN_RESTART", "CAN_MANAGE_RUN"),
        ("warehouses", "CAN_USE", "CAN_ATTACH_TO"),
    ],
)
def test_patch_validates_levels_for_the_resource_type(
    client: TestClient,
    mock: DatabricksMock,
    object_type: str,
    valid_level: str,
    invalid_level: str,
) -> None:
    key = (object_type, "fixture")
    mock.state.permissions[key] = {"access_control_list": []}
    url = f"/api/2.0/permissions/{object_type}/fixture"
    permission = {"group_name": "readers", "permission_level": invalid_level}
    revision = mock.state.revision
    assert (
        client.patch(url, json={"access_control_list": [permission]}).status_code == 400
    )
    assert client.get(url).json() == {"access_control_list": []}
    assert mock.state.revision == revision

    permission["permission_level"] = valid_level
    assert (
        client.patch(url, json={"access_control_list": [permission]}).status_code == 200
    )
    assert client.get(url).json()["access_control_list"] == [
        {
            "group_name": "readers",
            "all_permissions": [{"permission_level": valid_level}],
        }
    ]
