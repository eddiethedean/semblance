"""Workspace authorization through the shared profile and native ACLs."""

from fastapi.testclient import TestClient

from semblance.security import (
    CredentialScheme,
    Principal,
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
