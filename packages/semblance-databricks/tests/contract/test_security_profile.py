"""Workspace authorization through the shared profile and native ACLs."""

from copy import deepcopy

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
            {"user_name": owner, "permission_level": "CAN_MANAGE"},
            {"user_name": "reader", "permission_level": "CAN_VIEW"},
        ]
    }
    with TestClient(mock.as_fastapi()) as client:
        missing = client.get(job, params={"job_id": "1001"})
        assert missing.status_code == 401
        assert missing.headers["www-authenticate"] == "Bearer"
        denied = client.patch(acl, headers=_bearer("fixture-reader"), json=update)
        assert denied.status_code == 403
        assert denied.json()["error_code"] == "PERMISSION_DENIED"
        assert denied.headers["x-databricks-request-id"]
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
        assert (
            client.patch(acl, headers=_bearer("fixture-owner"), json=update).status_code
            == 200
        )
        visible = client.get("/api/2.2/jobs/list", headers=_bearer("fixture-reader"))
        assert [row["job_id"] for row in visible.json()["jobs"]] == [1001]
        assert (
            client.get(
                job, headers=_bearer("fixture-reader"), params={"job_id": "1001"}
            ).status_code
            == 200
        )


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
