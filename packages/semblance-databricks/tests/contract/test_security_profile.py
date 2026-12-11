"""Workspace authorization through the shared profile and native ACLs."""

from copy import deepcopy
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from semblance.security import (
    CredentialScheme,
    Principal,
    SecurityContext,
    SecurityPolicy,
    SecurityProfile,
)
from semblance_databricks import DatabricksMock, DatabricksMockConfig, TokenGrant


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def test_workspace_pat_and_acl_update_change_visible_jobs() -> None:
    owner = "user@acme.example"
    profile = SecurityProfile(
        principals={
            owner: Principal(owner, tenant="acme"),
            "reader": Principal("reader", tenant="acme"),
            "outsider": Principal("outsider", tenant="other"),
        },
        schemes={"workspace": CredentialScheme("oauth")},
        default=SecurityPolicy(requirements=(("workspace",),)),
    )
    mock = DatabricksMock(
        DatabricksMockConfig(
            security=profile,
            security_tenant="acme",
            enforce_workspace_acls=True,
            tokens=(
                TokenGrant("fixture-owner", subject=owner),
                TokenGrant("fixture-reader", subject="reader"),
                TokenGrant("fixture-outsider", subject="outsider"),
            ),
        ),
    ).load_bundled_fixture()
    acl = "/api/2.0/permissions/jobs/1001"
    job = "/api/2.2/jobs/get"
    update = {
        "access_control_list": [
            {"user_name": "reader", "permission_level": "CAN_VIEW"},
        ]
    }
    with TestClient(mock.as_fastapi()) as client:
        missing = client.get(job, params={"job_id": "1001"})
        assert missing.status_code == 401
        assert missing.headers["www-authenticate"] == "Bearer"
        invalid = client.get(
            job, headers=_bearer("unknown-token"), params={"job_id": "1001"}
        )
        assert invalid.status_code == 401
        assert invalid.headers["www-authenticate"] == 'Bearer error="invalid_token"'
        before = client.get(acl, headers=_bearer("fixture-owner")).json()
        revision = mock.state.revision
        denied = client.patch(acl, headers=_bearer("fixture-reader"), json=update)
        assert denied.status_code == 403
        assert denied.json()["error_code"] == "PERMISSION_DENIED"
        assert denied.headers["x-databricks-request-id"]
        assert client.get(acl, headers=_bearer("fixture-owner")).json() == before
        assert mock.state.revision == revision
        assert (
            client.get(
                job, headers=_bearer("fixture-reader"), params={"job_id": "1001"}
            ).status_code
            == 403
        )
        assert (
            client.get(
                job, headers=_bearer("fixture-outsider"), params={"job_id": "1001"}
            ).status_code
            == 403
        )
        changed = client.patch(acl, headers=_bearer("fixture-owner"), json=update)
        assert changed.status_code == 200
        assert mock.state.revision == revision + 1
        assert (
            client.get(acl, headers=_bearer("fixture-owner")).json() == changed.json()
        )
        visible = client.get("/api/2.2/jobs/list", headers=_bearer("fixture-reader"))
        assert [row["job_id"] for row in visible.json()["jobs"]] == [1001]
        assert (
            client.get(
                job, headers=_bearer("fixture-reader"), params={"job_id": "1001"}
            ).status_code
            == 200
        )


def _job_acl_mock(
    tmp_path: Path, *, preview_enabled: bool, permission: str
) -> DatabricksMock:
    fixture = tmp_path / "jobs.yaml"
    fixture.write_text(
        """
version: 1
jobs:
  - {job_id: "1001", name: ordinary, creator_user_name: owner}
  - {job_id: "1002", name: folder, creator_user_name: owner, in_workspace_folder: true}
""",
        encoding="utf-8",
    )
    profile = SecurityProfile(
        principals={
            "owner": Principal("owner"),
            "member": Principal("member"),
            "admin": Principal("admin", roles=("workspace_admin",)),
        },
        schemes={"workspace": CredentialScheme("oauth")},
        default=SecurityPolicy(requirements=(("workspace",),)),
    )
    mock = DatabricksMock(
        DatabricksMockConfig(
            security=profile,
            enforce_workspace_acls=True,
            jobs_in_folders_preview=preview_enabled,
            tokens=(
                TokenGrant("fixture-owner", subject="owner"),
                TokenGrant("fixture-member", subject="member"),
                TokenGrant("fixture-admin", subject="admin"),
            ),
        )
    ).load_fixture(fixture)
    for job_id in mock.state.jobs:
        mock.state.permissions[("jobs", job_id)]["access_control_list"].append(
            {"user_name": "member", "permission_level": permission}
        )
    return mock


def test_job_ownership_transfer_requires_admin_and_one_owner(tmp_path: Path) -> None:
    mock = _job_acl_mock(tmp_path, preview_enabled=False, permission="CAN_MANAGE")
    acl = mock.state.permissions[("jobs", "1001")]["access_control_list"]
    acl[0] = {"user_name": "owner", "permission_level": "IS_OWNER"}
    member = _bearer("fixture-member")
    admin = _bearer("fixture-admin")
    url = "/api/2.0/permissions/jobs/1001"
    demote_owner = {"user_name": "owner", "permission_level": "CAN_VIEW"}
    promote_member = {"user_name": "member", "permission_level": "IS_OWNER"}
    transfer = {"access_control_list": [demote_owner, promote_member]}

    with TestClient(mock.as_fastapi()) as client:
        before = client.get(url, headers=admin).json()
        revision = mock.state.revision
        denied = client.patch(url, headers=member, json=transfer)
        assert denied.status_code == 403
        assert denied.json()["error_code"] == "PERMISSION_DENIED"
        assert client.get(url, headers=admin).json() == before
        assert mock.state.revision == revision

        for entry in (demote_owner, promote_member):
            invalid = client.patch(
                url, headers=admin, json={"access_control_list": [entry]}
            )
            assert invalid.status_code == 400
            assert invalid.json()["error_code"] == "INVALID_PARAMETER_VALUE"
            assert client.get(url, headers=admin).json() == before
            assert mock.state.revision == revision

        transferred = client.patch(url, headers=admin, json=transfer)
        assert transferred.status_code == 200
        assert transferred.json()["access_control_list"] == [
            {
                "user_name": "owner",
                "all_permissions": [{"permission_level": "CAN_VIEW"}],
            },
            {
                "user_name": "member",
                "all_permissions": [{"permission_level": "IS_OWNER"}],
            },
        ]
        assert client.get(url, headers=member).json() == transferred.json()
        assert mock.state.revision == revision + 1

        retried = client.patch(url, headers=admin, json=transfer)
        assert retried.status_code == 200
        assert retried.json() == transferred.json()
        assert mock.state.revision == revision + 1


@pytest.mark.parametrize("preview_enabled", [False, True])
def test_patch_job_editor_grant_requires_folder_preview(
    tmp_path: Path, preview_enabled: bool
) -> None:
    mock = _job_acl_mock(
        tmp_path, preview_enabled=preview_enabled, permission="CAN_VIEW"
    )
    headers = _bearer("fixture-owner")
    update = {
        "access_control_list": [{"user_name": "member", "permission_level": "CAN_EDIT"}]
    }
    with TestClient(mock.as_fastapi()) as client:
        for job_id in ("1001", "1002"):
            url = f"/api/2.0/permissions/jobs/{job_id}"
            revision = mock.state.revision
            expected = 200 if preview_enabled and job_id == "1002" else 400
            assert (
                client.patch(url, headers=headers, json=update).status_code == expected
            )
            assert mock.state.revision == revision + (expected == 200)


@pytest.mark.parametrize("preview_enabled", [False, True])
@pytest.mark.parametrize("job_id", ["1001", "1002"], ids=["ordinary", "folder"])
@pytest.mark.parametrize(
    "permission", ["CAN_VIEW", "CAN_EDIT", "CAN_MANAGE", "IS_OWNER"]
)
def test_job_acl_levels_follow_folders_preview(
    tmp_path: Path, preview_enabled: bool, job_id: str, permission: str
) -> None:
    mock = _job_acl_mock(
        tmp_path, preview_enabled=preview_enabled, permission=permission
    )
    eligible_editor = permission == "CAN_EDIT" and preview_enabled and job_id == "1002"
    can_manage = permission in {"CAN_MANAGE", "IS_OWNER"}
    can_read = eligible_editor or permission != "CAN_EDIT"
    expected_settings: dict[str, object] = {"name": "updated"}
    if can_manage:
        expected_settings["run_as"] = {"user_name": "member"}
    params = {"job_id": job_id}
    headers = _bearer("fixture-member")
    with TestClient(mock.as_fastapi()) as client:
        response = client.get("/api/2.2/jobs/get", headers=headers, params=params)
        assert response.status_code == (200 if can_read else 403)
        before = client.get(
            "/api/2.2/jobs/get", headers=_bearer("fixture-owner"), params=params
        ).json()
        revision = mock.state.revision
        response = client.post(
            "/api/2.2/jobs/reset",
            headers=headers,
            json={**params, "new_settings": expected_settings},
        )
        after = client.get(
            "/api/2.2/jobs/get", headers=_bearer("fixture-owner"), params=params
        ).json()
        if eligible_editor or can_manage:
            assert response.status_code == 200
            assert after["settings"] == expected_settings
        else:
            assert response.status_code == 403
            assert response.json()["error_code"] == "PERMISSION_DENIED"
            assert after == before
            assert mock.state.revision == revision


@pytest.mark.parametrize(
    "version,settings_field", [("2.2", "new_settings"), ("2.1", "settings")]
)
def test_job_editor_reset_preserves_run_as(
    tmp_path: Path, version: str, settings_field: str
) -> None:
    mock = _job_acl_mock(tmp_path, preview_enabled=True, permission="CAN_EDIT")
    params = {"job_id": "1002"}
    owner_settings = {
        "name": "folder",
        "run_as": {"service_principal_name": "job-runner"},
    }
    editor = _bearer("fixture-member")
    reset = f"/api/{version}/jobs/reset"
    with TestClient(mock.as_fastapi()) as client:
        assert (
            client.post(
                reset,
                headers=_bearer("fixture-owner"),
                json={**params, settings_field: owner_settings},
            ).status_code
            == 200
        )
        replacement = {**owner_settings, "name": "updated"}
        assert (
            client.post(
                reset, headers=editor, json={**params, settings_field: replacement}
            ).status_code
            == 200
        )
        before = client.get(f"/api/{version}/jobs/get", headers=editor, params=params)
        assert before.status_code == 200
        assert before.json()["settings"] == replacement
        revision = mock.state.revision
        for denied_settings in (
            {"name": "denied", "run_as": {"user_name": "member"}},
            {"name": "denied"},
            {"name": "denied", "run_as": None},
        ):
            denied = client.post(
                reset, headers=editor, json={**params, settings_field: denied_settings}
            )
            assert denied.status_code == 403
            assert denied.json()["error_code"] == "PERMISSION_DENIED"
            after = client.get(
                f"/api/{version}/jobs/get", headers=editor, params=params
            )
            assert after.status_code == 200
            assert after.json() == before.json()
            assert mock.state.revision == revision


def test_acl_levels_follow_cluster_job_and_warehouse_operations() -> None:
    profile = SecurityProfile(
        principals={"member": Principal("member")},
        schemes={"workspace": CredentialScheme("oauth")},
        default=SecurityPolicy(requirements=(("workspace",),)),
    )
    mock = DatabricksMock(
        DatabricksMockConfig(
            security=profile,
            enforce_workspace_acls=True,
            tokens=(TokenGrant("fixture-member", subject="member"),),
        ),
    ).load_bundled_fixture()
    cluster = "0101-acme-0001"
    cluster_acl = [{"user_name": "member", "permission_level": "CAN_ATTACH_TO"}]
    mock.state.permissions[("clusters", cluster)] = {"access_control_list": cluster_acl}
    mock.state.permissions[("jobs", "1001")] = {
        "access_control_list": [
            {"user_name": "member", "permission_level": "CAN_MANAGE_RUN"}
        ],
    }
    warehouse_acl = [{"user_name": "member", "permission_level": "CAN_VIEW"}]
    mock.state.permissions[("warehouses", "wh-acme")] = {
        "access_control_list": warehouse_acl
    }
    headers = _bearer("fixture-member")
    with TestClient(mock.as_fastapi()) as client:
        restart = "/api/2.1/clusters/restart"
        original = mock.state.clusters[cluster].state
        assert (
            client.post(
                restart, headers=headers, json={"cluster_id": cluster}
            ).status_code
            == 403
        )
        assert mock.state.clusters[cluster].state == original
        cluster_acl[0]["permission_level"] = "CAN_RESTART"
        assert (
            client.post(
                restart, headers=headers, json={"cluster_id": cluster}
            ).status_code
            == 200
        )
        submitted = client.post(
            "/api/2.2/jobs/runs/submit", headers=headers, json={"job_id": 1001}
        )
        assert submitted.status_code == 200
        assert (
            client.post(
                "/api/2.2/jobs/runs/cancel", headers=headers, json=submitted.json()
            ).status_code
            == 200
        )
        assert (
            client.post(
                "/api/2.2/jobs/reset", headers=headers, json={"job_id": 1001}
            ).status_code
            == 403
        )
        sql = "/api/2.0/sql/statements"
        statement = {"warehouse_id": "wh-acme", "statement": "SELECT 1"}
        assert client.post(sql, headers=headers, json=statement).status_code == 403
        warehouse_acl[0]["permission_level"] = "CAN_MONITOR"
        started = client.post(sql, headers=headers, json=statement)
        assert started.status_code == 200
        result = client.get(f"{sql}/{started.json()['statement_id']}", headers=headers)
        assert result.status_code == 200
        assert result.json()["result"] == started.json()["result"]


@pytest.mark.parametrize("api_version", ["2.0", "2.1"])
def test_cluster_create_uses_validated_settings_and_verified_identity(
    api_version: str,
) -> None:
    seen: list[object] = []

    def inspect_settings(context: SecurityContext, resource: object) -> bool:
        seen.append(resource)
        return True

    profile = SecurityProfile(
        principals={
            "member": Principal("member", tenant="acme"),
            "outsider": Principal("outsider", tenant="other"),
            "peer": Principal("peer", tenant="acme"),
        },
        schemes={"workspace": CredentialScheme("oauth")},
        default=SecurityPolicy(
            requirements=(("workspace",),),
            owner_field="creator_user_name",
            tenant_field="workspace_id",
            resource_check=inspect_settings,
            write_roles={"owner": {"cluster_admin"}},
        ),
    )
    mock = DatabricksMock(
        DatabricksMockConfig(
            security=profile,
            security_tenant="acme",
            enforce_workspace_acls=True,
            tokens=(
                TokenGrant("fixture-member", subject="member"),
                TokenGrant("fixture-outsider", subject="outsider"),
                TokenGrant("fixture-peer", subject="peer"),
            ),
        )
    ).load_bundled_fixture()
    assert mock.security is not None
    original_clusters = deepcopy(mock.state.clusters)
    original_permissions = deepcopy(mock.state.permissions)
    original_revision = mock.state.revision
    path = f"/api/{api_version}/clusters/create"
    settings = {
        "cluster_name": "policy-cluster",
        "num_workers": "2",
        "startup_delay_ticks": "3",
        "creator_user_name": "submitted-owner",
        "workspace_id": "submitted-workspace",
        "resource_kind": "submitted-kind",
        "state": "RUNNING",
    }

    with TestClient(mock.as_fastapi()) as client:
        wrong_tenant = client.post(
            path, headers=_bearer("fixture-outsider"), json=settings
        )
        assert wrong_tenant.status_code == 403
        assert mock.security.audit_events[-1].reason == "workspace_tenant"

        protected_field = client.post(
            path, headers=_bearer("fixture-member"), json={**settings, "owner": "other"}
        )
        assert protected_field.status_code == 403
        assert mock.security.audit_events[-1].reason == "write_field_denied"

        checks_before_invalid = len(seen)
        invalid = client.post(
            path,
            headers=_bearer("fixture-member"),
            json={**settings, "num_workers": "bad"},
        )
        assert invalid.status_code == 400
        assert len(seen) == checks_before_invalid
        assert mock.state.clusters == original_clusters
        assert mock.state.permissions == original_permissions
        assert mock.state.revision == original_revision

        created = client.post(path, headers=_bearer("fixture-member"), json=settings)
        assert created.status_code == 200
        cluster_id = created.json()["cluster_id"]
        record = deepcopy(mock.state.clusters[cluster_id])
        create_resource = seen[-1]
        cluster_params = {"cluster_id": cluster_id}
        creator = _bearer("fixture-member")
        detail_path = f"/api/{api_version}/clusters/get"
        detail = client.get(detail_path, headers=creator, params=cluster_params)
        assert detail.status_code == 200
        listed = client.get(f"/api/{api_version}/clusters/list", headers=creator)
        assert listed.status_code == 200
        assert listed.json()["clusters"] == [detail.json()]
        assert "owner" not in detail.json()
        assert "workspace_id" not in detail.json()
        assert (
            client.post(
                f"/api/{api_version}/clusters/restart",
                headers=creator,
                json=cluster_params,
            ).status_code
            == 200
        )

        acl_path = f"/api/2.0/permissions/clusters/{cluster_id}"
        permissions = client.get(acl_path, headers=creator)
        assert permissions.status_code == 200
        creator_grants = permissions.json()["access_control_list"]
        assert creator_grants == [
            {
                "user_name": "member",
                "all_permissions": [{"permission_level": "CAN_MANAGE"}],
            }
        ]
        assert (
            client.patch(
                acl_path,
                headers=creator,
                json={
                    "access_control_list": [
                        *creator_grants,
                        {"user_name": "peer", "permission_level": "CAN_MANAGE"},
                    ]
                },
            ).status_code
            == 200
        )
        assert (
            client.get(
                detail_path, headers=_bearer("fixture-peer"), params=cluster_params
            ).status_code
            == 403
        )
        assert mock.security.audit_events[-1].reason == "resource_denied"

    assert create_resource == {
        "cluster_name": "policy-cluster",
        "spark_version": "13.3.x-scala2.12",
        "node_type_id": "i3.xlarge",
        "num_workers": 2,
        "startup_delay_ticks": 3,
        "startup_failure": False,
        "state": "PENDING",
        "resource_kind": "clusters",
        "owner": "member",
        "creator_user_name": "member",
        "tenant": "acme",
        "workspace_id": "acme",
    }
    assert (record.num_workers, record.ticks_remaining, record.state) == (
        2,
        3,
        "PENDING",
    )
    assert record.security_owner == "member"


def test_cluster_create_tenant_policy_requires_configured_workspace_tenant() -> None:
    profile = SecurityProfile(
        principals={"member": Principal("member", tenant="acme")},
        schemes={"workspace": CredentialScheme("oauth")},
        default=SecurityPolicy(
            requirements=(("workspace",),), tenant_field="workspace_id"
        ),
    )
    mock = DatabricksMock(
        DatabricksMockConfig(
            security=profile,
            tokens=(TokenGrant("fixture-member", subject="member"),),
        )
    )
    assert mock.security is not None
    with TestClient(mock.as_fastapi()) as client:
        denied = client.post(
            "/api/2.1/clusters/create",
            headers=_bearer("fixture-member"),
            json={"cluster_name": "policy-cluster", "workspace_id": "acme"},
        )
    assert denied.status_code == 403
    assert mock.security.audit_events[-1].reason == "resource_denied"
    assert mock.state.clusters == {}
    assert mock.state.permissions == {}
