"""SQL warehouses and statement execution (no Spark)."""

from __future__ import annotations

from collections.abc import Mapping
from copy import deepcopy
from typing import Any

from fastapi import APIRouter, Request

from semblance.security_adapter import (
    SecurityRoute,
    authorize_resource,
    security_context,
    security_page,
)
from semblance_databricks.errors import DatabricksError
from semblance_databricks.http import json_object
from semblance_databricks.ids import make_id
from semblance_databricks.pagination import paginate
from semblance_databricks.security import (
    actor,
    creator_acl,
    require_result_owner,
    require_workspace,
    resource_key,
    workspace_visible,
)
from semblance_databricks.services.deps import mock_from
from semblance_databricks.state import DatabricksState, WarehouseRecord


def _warehouse_payload(rec: WarehouseRecord) -> dict[str, Any]:
    return {
        "id": rec.id,
        "name": rec.name,
        "state": rec.state,
        "cluster_size": rec.cluster_size,
    }


def _scoped_statement_state(
    request: Request, state: DatabricksState
) -> DatabricksState:
    if security_context(request) is None:
        return state
    scoped = DatabricksState(seed=state.seed)
    scoped.revision = state.revision
    scoped.warehouses = {
        key: deepcopy(rec)
        for key, rec in state.warehouses.items()
        if workspace_visible(
            request,
            "warehouses",
            key,
            {**_warehouse_payload(rec), **resource_key("warehouses", key)},
        )
    }
    scoped.jobs = {
        key: deepcopy(rec)
        for key, rec in state.jobs.items()
        if workspace_visible(
            request, "jobs", key, {**state.job_json(rec), **resource_key("jobs", key)}
        )
    }
    scoped.clusters = {
        key: deepcopy(rec)
        for key, rec in state.clusters.items()
        if not rec.deleted
        and workspace_visible(
            request,
            "clusters",
            key,
            {**state.cluster_json(rec), **resource_key("clusters", key)},
        )
    }
    scoped.runs = {
        key: deepcopy(rec)
        for key, rec in state.runs.items()
        if rec.security_owner is not None
        and rec.security_owner == actor(request)
        and (rec.job_id is None or rec.job_id in scoped.jobs)
    }
    return scoped


def _callback_chunks(payload: object) -> list[list[list[Any]]]:
    if not isinstance(payload, Mapping):
        raise DatabricksError(
            500, "INTERNAL_ERROR", "SQL statement callback must return a mapping"
        )

    explicit_chunks = "chunks" in payload
    if explicit_chunks:
        chunks = payload["chunks"]
    elif "data_array" in payload:
        chunks = [payload["data_array"]]
    else:
        raise DatabricksError(
            500,
            "INTERNAL_ERROR",
            "SQL statement callback must return chunks or data_array",
        )
    if not isinstance(chunks, list) or any(
        not isinstance(chunk, list) or any(not isinstance(row, list) for row in chunk)
        for chunk in chunks
    ):
        raise DatabricksError(
            500,
            "INTERNAL_ERROR",
            "SQL statement callback must return chunks of row arrays",
        )

    if not explicit_chunks and not chunks[0]:
        return []
    return deepcopy(chunks)


def _statement_payload(statement_id: str, rec: dict[str, Any]) -> dict[str, Any]:
    chunks: list[Any] = rec.get("chunks") or []
    index = int(rec.get("chunk_index", 0))
    if index < 0:
        raise DatabricksError(
            400, "INVALID_PARAMETER_VALUE", "chunk_index must be >= 0"
        )
    if not chunks:
        chunk: Any = []
    elif index >= len(chunks):
        raise DatabricksError(404, "RESOURCE_DOES_NOT_EXIST", "Chunk not found")
    else:
        chunk = chunks[index]
    next_chunk = None
    if index + 1 < len(chunks):
        next_chunk = index + 1
    result: dict[str, Any] = {
        "chunk_index": index,
        "row_count": len(chunk) if isinstance(chunk, list) else 0,
        "data_array": chunk,
    }
    if next_chunk is not None:
        result["next_chunk_internal"] = next_chunk
    return {
        "statement_id": statement_id,
        "status": {"state": rec.get("state", "SUCCEEDED")},
        "manifest": {
            "format": "JSON_ARRAY",
            "total_chunk_count": len(chunks),
            "total_row_count": sum(
                len(c) if isinstance(c, list) else 0 for c in chunks
            ),
        },
        "result": result,
    }


def create_dbsql_router() -> APIRouter:
    router = APIRouter(route_class=SecurityRoute)

    @router.get("/api/2.0/sql/warehouses")
    def list_warehouses(
        request: Request,
        page_size: int | None = None,
        page_token: str | None = None,
    ) -> dict[str, Any]:
        mock = mock_from(request)
        state = mock.state
        revision = state.revision
        items = [
            item
            for warehouse in state.warehouses.values()
            for item in (_warehouse_payload(warehouse),)
            if workspace_visible(
                request,
                "warehouses",
                warehouse.id,
                {**item, **resource_key("warehouses", warehouse.id)},
            )
        ]
        page, nxt = paginate(
            items,
            page_size=page_size,
            page_token=page_token,
            resource=security_page(request, "warehouses"),
            codec=mock.page_token_codec,
            revision=revision,
            default_page_size=mock.config.default_page_size,
            max_page_size=mock.config.max_page_size,
        )
        body: dict[str, Any] = {"warehouses": page}
        if nxt:
            body["next_page_token"] = nxt
        return body

    @router.post("/api/2.0/sql/warehouses")
    async def create_warehouse(request: Request) -> dict[str, Any]:
        mock = mock_from(request)
        body = await json_object(request, mock.config.max_json_body_bytes)
        authorize_resource(
            request,
            {**body, "resource_kind": "warehouses", "owner": actor(request)},
            fields=tuple(body),
        )
        name = str(body.get("name", "warehouse"))
        wid = make_id("warehouse", f"{name}:{mock.state.next_seq()}", mock.config.seed)
        rec = WarehouseRecord(
            id=wid,
            name=name,
            cluster_size=str(body.get("cluster_size", "X-Small")),
        )
        mock.state.warehouses[wid] = rec
        mock.state.permissions[("warehouses", wid)] = {
            "object_id": wid,
            "object_type": "warehouses",
            "access_control_list": creator_acl(request),
        }
        mock.state.bump()
        return {"id": wid}

    @router.get("/api/2.0/sql/warehouses/{warehouse_id}")
    def get_warehouse(request: Request, warehouse_id: str) -> dict[str, Any]:
        mock = mock_from(request)
        rec = mock.state.warehouses.get(warehouse_id)
        if rec is None:
            raise DatabricksError(404, "RESOURCE_DOES_NOT_EXIST", "Warehouse not found")
        item = _warehouse_payload(rec)
        require_workspace(
            request,
            "warehouses",
            warehouse_id,
            "read",
            payload={**item, **resource_key("warehouses", warehouse_id)},
        )
        return item

    @router.delete("/api/2.0/sql/warehouses/{warehouse_id}")
    def delete_warehouse(request: Request, warehouse_id: str) -> dict[str, Any]:
        mock = mock_from(request)
        if warehouse_id not in mock.state.warehouses:
            raise DatabricksError(404, "RESOURCE_DOES_NOT_EXIST", "Warehouse not found")
        item = _warehouse_payload(mock.state.warehouses[warehouse_id])
        require_workspace(
            request,
            "warehouses",
            warehouse_id,
            "manage",
            payload={**item, **resource_key("warehouses", warehouse_id)},
        )
        del mock.state.warehouses[warehouse_id]
        mock.state.permissions.pop(("warehouses", warehouse_id), None)
        mock.state.bump()
        return {}

    @router.post("/api/2.0/sql/statements")
    async def execute_statement(request: Request) -> dict[str, Any]:
        mock = mock_from(request)
        body = await json_object(request, mock.config.max_json_body_bytes)
        warehouse_id = str(body.get("warehouse_id") or "")
        sql = str(body.get("statement", ""))
        if not warehouse_id:
            raise DatabricksError(
                400, "INVALID_PARAMETER_VALUE", "warehouse_id required"
            )
        if warehouse_id not in mock.state.warehouses:
            raise DatabricksError(404, "RESOURCE_DOES_NOT_EXIST", "Warehouse not found")
        item = _warehouse_payload(mock.state.warehouses[warehouse_id])
        require_workspace(
            request,
            "warehouses",
            warehouse_id,
            "use",
            payload={**item, **resource_key("warehouses", warehouse_id)},
            fields=tuple(body),
        )
        callback = mock.state.statement_callbacks.get(
            sql
        ) or mock.state.statement_callbacks.get(warehouse_id)
        if callback is not None:
            payload = callback(body, _scoped_statement_state(request, mock.state))
            chunks = _callback_chunks(payload)
        else:
            chunks = [[["ok"]]]
        sid = make_id("statement", f"{sql}:{mock.state.next_seq()}", mock.config.seed)
        rec = {
            "state": "SUCCEEDED",
            "chunks": chunks,
            "chunk_index": 0,
            "security_owner": actor(request),
            "warehouse_id": warehouse_id,
        }
        mock.state.statements[sid] = rec
        mock.state.bump()
        return _statement_payload(sid, rec)

    @router.get("/api/2.0/sql/statements/{statement_id}")
    def get_statement(
        request: Request,
        statement_id: str,
        chunk_index: int | None = None,
    ) -> dict[str, Any]:
        mock = mock_from(request)
        rec = mock.state.statements.get(statement_id)
        if rec is None:
            raise DatabricksError(404, "RESOURCE_DOES_NOT_EXIST", "Statement not found")
        payload = {
            **resource_key("statements", statement_id),
            "owner": rec.get("security_owner"),
            "warehouse_id": rec.get("warehouse_id"),
        }
        warehouse_id = rec.get("warehouse_id")
        if warehouse_id is None:
            authorize_resource(request, payload)
        else:
            require_workspace(
                request, "warehouses", warehouse_id, "use", payload=payload
            )
        require_result_owner(request, rec.get("security_owner"))
        if chunk_index is not None:
            rec = {**rec, "chunk_index": chunk_index}
        return _statement_payload(statement_id, rec)

    return router
