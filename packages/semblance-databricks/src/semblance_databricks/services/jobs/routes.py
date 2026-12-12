"""Jobs 2.2 (primary) and 2.1 representative aliases."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Request

from semblance.security_adapter import SecurityRoute, authorize_resource, security_page
from semblance_databricks.errors import DatabricksError
from semblance_databricks.http import json_object
from semblance_databricks.pagination import paginate
from semblance_databricks.security import (
    Access,
    actor,
    creator_acl,
    require_job_run_as_change,
    require_result_owner,
    require_workspace,
    resource_key,
    workspace_visible,
)
from semblance_databricks.services.deps import mock_from, require_fail_stage
from semblance_databricks.state import JobRecord, RunRecord

_TERMINAL_RUNS = {"TERMINATED", "SKIPPED", "INTERNAL_ERROR"}


def _require_run(
    request: Request, run: RunRecord, access: Access, fields: tuple[str, ...] = ()
) -> None:
    payload = {
        **mock_from(request).state.run_json(run),
        **resource_key("runs", run.run_id),
        "owner": run.security_owner,
    }
    if run.job_id is None:
        authorize_resource(request, payload, fields=fields)
        require_result_owner(request, run.security_owner)
    else:
        require_workspace(
            request, "jobs", run.job_id, access, payload=payload, fields=fields
        )


def _add_jobs_routes(router: APIRouter, prefix: str) -> None:
    slug = prefix.replace("/", "_")

    @router.get(f"{prefix}/jobs/list", name=f"list_jobs{slug}")
    def list_jobs(
        request: Request,
        limit: int | None = None,
        page_token: str | None = None,
    ) -> dict[str, Any]:
        mock = mock_from(request)
        state = mock.state
        state.maybe_tick_real(mock.config.clock)
        revision = state.revision
        jobs = sorted(state.jobs.values(), key=lambda rec: rec.job_id)
        items = [
            item
            for job in jobs
            for item in [state.job_json(job)]
            if workspace_visible(
                request,
                "jobs",
                job.job_id,
                {
                    **item,
                    **resource_key("jobs", job.job_id),
                    "owner": job.creator_user_name,
                },
            )
        ]
        page, nxt = paginate(
            items,
            page_size=limit,
            page_token=page_token,
            resource=security_page(request, "jobs"),
            codec=mock.page_token_codec,
            revision=revision,
            default_page_size=mock.config.default_page_size,
            max_page_size=mock.config.max_page_size,
        )
        body: dict[str, Any] = {"jobs": page, "has_more": nxt is not None}
        if nxt:
            body["next_page_token"] = nxt
        return body

    @router.get(f"{prefix}/jobs/get", name=f"get_job{slug}")
    def get_job(request: Request, job_id: str | None = None) -> dict[str, Any]:
        mock = mock_from(request)
        if not job_id:
            raise DatabricksError(400, "INVALID_PARAMETER_VALUE", "job_id required")
        rec = mock.state.jobs.get(str(job_id))
        if rec is None:
            raise DatabricksError(404, "RESOURCE_DOES_NOT_EXIST", "Job not found")
        item = mock.state.job_json(rec)
        require_workspace(
            request,
            "jobs",
            rec.job_id,
            "read",
            payload={
                **item,
                **resource_key("jobs", rec.job_id),
                "owner": rec.creator_user_name,
            },
        )
        return item

    @router.get(f"{prefix}/jobs/runs/get", name=f"get_run{slug}")
    def get_run(request: Request, run_id: str | None = None) -> dict[str, Any]:
        mock = mock_from(request)
        mock.state.maybe_tick_real(mock.config.clock)
        if not run_id:
            raise DatabricksError(400, "INVALID_PARAMETER_VALUE", "run_id required")
        rec = mock.state.runs.get(str(run_id))
        if rec is None:
            raise DatabricksError(404, "RESOURCE_DOES_NOT_EXIST", "Run not found")
        _require_run(request, rec, "read")
        return mock.state.run_json(rec)

    @router.post(f"{prefix}/jobs/create", name=f"create_job{slug}")
    async def create_job(request: Request) -> dict[str, Any]:
        require_fail_stage(request, "before_validate")
        mock = mock_from(request)
        body = await json_object(request, mock.config.max_json_body_bytes)
        authorize_resource(
            request,
            {**body, "resource_kind": "jobs", "owner": actor(request)},
            fields=tuple(body),
        )
        require_fail_stage(request, "before_write")
        jid = mock.state.allocate_job_id()
        if isinstance(body.get("settings"), dict):
            settings = dict(body["settings"])
        else:
            settings = {key: value for key, value in body.items() if key != "job_id"}
        if "name" not in settings:
            settings["name"] = str(body.get("name") or "job")
        rec = JobRecord(job_id=jid, settings=settings)
        subject = actor(request)
        if subject is not None:
            rec.creator_user_name = subject
        mock.state.jobs[jid] = rec
        mock.state.permissions[("jobs", jid)] = {
            "object_id": jid,
            "object_type": "job",
            "access_control_list": creator_acl(request),
        }
        mock.state.bump()
        require_fail_stage(request, "after_write")
        return {"job_id": int(jid)}

    @router.post(f"{prefix}/jobs/reset", name=f"reset_job{slug}")
    async def reset_job(request: Request) -> dict[str, Any]:
        mock = mock_from(request)
        body = await json_object(request, mock.config.max_json_body_bytes)
        jid = str(body.get("job_id", ""))
        rec = mock.state.jobs.get(jid)
        if rec is None:
            raise DatabricksError(404, "RESOURCE_DOES_NOT_EXIST", "Job not found")
        require_workspace(
            request,
            "jobs",
            jid,
            "write",
            payload={
                **mock.state.job_json(rec),
                **resource_key("jobs", jid),
                "owner": rec.creator_user_name,
            },
            fields=tuple(body),
        )
        settings_raw = body.get("new_settings", body.get("settings"))
        if not isinstance(settings_raw, dict):
            raise DatabricksError(
                400, "INVALID_PARAMETER_VALUE", "settings must be an object"
            )
        if settings_raw.get("run_as") != rec.settings.get("run_as"):
            require_job_run_as_change(request, jid)
        rec.settings = dict(settings_raw)
        mock.state.bump()
        return {}

    @router.post(f"{prefix}/jobs/delete", name=f"delete_job{slug}")
    async def delete_job(request: Request) -> dict[str, Any]:
        mock = mock_from(request)
        body = await json_object(request, mock.config.max_json_body_bytes)
        jid = str(body.get("job_id", ""))
        if jid not in mock.state.jobs:
            raise DatabricksError(404, "RESOURCE_DOES_NOT_EXIST", "Job not found")
        rec = mock.state.jobs[jid]
        require_workspace(
            request,
            "jobs",
            jid,
            "manage",
            payload={
                **mock.state.job_json(rec),
                **resource_key("jobs", jid),
                "owner": rec.creator_user_name,
            },
            fields=tuple(body),
        )
        del mock.state.jobs[jid]
        mock.state.permissions.pop(("jobs", jid), None)
        mock.state.bump()
        return {}

    @router.post(f"{prefix}/jobs/runs/submit", name=f"submit_run{slug}")
    async def submit_run(request: Request) -> dict[str, Any]:
        mock = mock_from(request)
        body = await json_object(request, mock.config.max_json_body_bytes)
        job_id = str(body["job_id"]) if body.get("job_id") is not None else None
        if job_id is not None and job_id not in mock.state.jobs:
            raise DatabricksError(404, "RESOURCE_DOES_NOT_EXIST", "Job not found")
        if job_id is not None:
            job = mock.state.jobs[job_id]
            require_workspace(
                request,
                "jobs",
                job_id,
                "use",
                payload={
                    **mock.state.job_json(job),
                    **resource_key("jobs", job_id),
                    "owner": job.creator_user_name,
                },
                fields=tuple(body),
            )
        else:
            authorize_resource(
                request,
                {**body, "resource_kind": "runs", "owner": actor(request)},
                fields=tuple(body),
            )
        rid = mock.state.allocate_numeric_id(mock.state.runs, 2000)
        mock.state.runs[rid] = RunRecord(
            run_id=rid,
            job_id=job_id,
            run_name=str(body.get("run_name", "submit")),
            life_cycle_state="PENDING",
            ticks_remaining=2,
            output={"notebook_output": {"result": "pending"}},
            security_owner=actor(request),
        )
        mock.state.bump()
        return {"run_id": int(rid)}

    @router.post(f"{prefix}/jobs/runs/cancel", name=f"cancel_run{slug}")
    async def cancel_run(request: Request) -> dict[str, Any]:
        mock = mock_from(request)
        body = await json_object(request, mock.config.max_json_body_bytes)
        rid = str(body.get("run_id", ""))
        rec = mock.state.runs.get(rid)
        if rec is None:
            raise DatabricksError(404, "RESOURCE_DOES_NOT_EXIST", "Run not found")
        _require_run(request, rec, "use", tuple(body))
        if rec.life_cycle_state in _TERMINAL_RUNS:
            raise DatabricksError(400, "INVALID_STATE", "Run is not active")
        rec.canceling = True
        rec.life_cycle_state = "TERMINATING"
        mock.state.bump()
        return {}

    @router.get(f"{prefix}/jobs/runs/get-output", name=f"get_output{slug}")
    def get_output(request: Request, run_id: str | None = None) -> dict[str, Any]:
        mock = mock_from(request)
        if not run_id:
            raise DatabricksError(400, "INVALID_PARAMETER_VALUE", "run_id required")
        rec = mock.state.runs.get(str(run_id))
        if rec is None:
            raise DatabricksError(404, "RESOURCE_DOES_NOT_EXIST", "Run not found")
        _require_run(request, rec, "read")
        return {
            "metadata": mock.state.run_json(rec),
            "notebook_output": rec.output.get("notebook_output", {"result": ""}),
        }


def create_jobs_router() -> APIRouter:
    router = APIRouter(route_class=SecurityRoute)
    _add_jobs_routes(router, "/api/2.2")
    _add_jobs_routes(router, "/api/2.1")
    return router
