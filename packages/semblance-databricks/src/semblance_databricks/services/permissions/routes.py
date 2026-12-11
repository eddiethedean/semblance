"""Permissions GET/PATCH."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Request

from semblance.security_adapter import SecurityRoute
from semblance_databricks.errors import DatabricksError
from semblance_databricks.http import json_object
from semblance_databricks.security import (
    require_job_owner_change,
    require_workspace,
    workspace_acl_levels,
)
from semblance_databricks.services.deps import mock_from

_PRINCIPAL_FIELDS = ("user_name", "group_name", "service_principal_name")
_Principal = tuple[str, str]


def _principal(entry: dict[str, Any]) -> _Principal | None:
    fields = [field for field in _PRINCIPAL_FIELDS if field in entry]
    if len(fields) != 1:
        return None
    field = fields[0]
    name = entry[field]
    if isinstance(name, str) and name.strip():
        return field, name
    return None


def _direct_level(entry: dict[str, Any], principal_field: str) -> object:
    fields = entry.keys() - {principal_field}
    if fields == {"permission_level"}:
        return entry["permission_level"]
    if fields == {"all_permissions"}:
        grants = entry["all_permissions"]
        if isinstance(grants, list) and len(grants) == 1:
            grant = grants[0]
            if (
                isinstance(grant, dict)
                and grant.keys() <= {"permission_level", "inherited"}
                and grant.get("inherited", False) is False
            ):
                return grant.get("permission_level")
    return None


def _patch_updates(body: dict[str, Any], allowed: set[str]) -> dict[_Principal, str]:
    entries = body.get("access_control_list", [])
    if body.keys() - {"access_control_list"} or not isinstance(entries, list):
        raise DatabricksError(400, "INVALID_PARAMETER_VALUE", "Expected an ACL array")
    updates: dict[_Principal, str] = {}
    for entry in entries:
        principal = _principal(entry) if isinstance(entry, dict) else None
        if principal is None or principal in updates:
            raise DatabricksError(
                400,
                "INVALID_PARAMETER_VALUE",
                "Each ACL entry needs a unique principal",
            )
        level = _direct_level(entry, principal[0])
        if (
            not isinstance(level, str)
            or level not in allowed
            or (level == "IS_OWNER" and principal[0] == "group_name")
        ):
            raise DatabricksError(
                400,
                "INVALID_PARAMETER_VALUE",
                "Invalid permission level for this ACL entry",
            )
        updates[principal] = level
    return updates


def _merge_acl(
    current: list[Any] | tuple[Any, ...], updates: dict[_Principal, str]
) -> list[Any]:
    merged: list[Any] = []
    replacements: dict[_Principal, dict[str, Any]] = {}
    for entry in current:
        principal = _principal(entry) if isinstance(entry, dict) else None
        if principal is None or principal not in updates:
            merged.append(entry)
            continue
        replacement = replacements.get(principal)
        if replacement is None:
            replacement = {
                **entry,
                "all_permissions": [{"permission_level": updates[principal]}],
            }
            replacement.pop("permission_level", None)
            replacements[principal] = replacement
            merged.append(replacement)
        grants = entry.get("all_permissions", ())
        if isinstance(grants, (list, tuple)):
            replacement["all_permissions"].extend(
                grant
                for grant in grants
                if isinstance(grant, dict) and grant.get("inherited") is True
            )
    for (field, name), level in updates.items():
        if (field, name) not in replacements:
            merged.append(
                {field: name, "all_permissions": [{"permission_level": level}]}
            )
    return merged


def _job_owners(acl: list[Any] | tuple[Any, ...]) -> set[_Principal]:
    owners: set[_Principal] = set()
    for entry in acl:
        principal = _principal(entry) if isinstance(entry, dict) else None
        if principal is None:
            continue
        grants = entry.get("all_permissions", ())
        if entry.get("permission_level") == "IS_OWNER" or (
            isinstance(grants, (list, tuple))
            and any(
                isinstance(grant, dict)
                and grant.get("inherited") is not True
                and grant.get("permission_level") == "IS_OWNER"
                for grant in grants
            )
        ):
            owners.add(principal)
    return owners


def _validate_job_ownership(
    request: Request, job_id: str, current: list[Any] | tuple[Any, ...], acl: list[Any]
) -> None:
    owners = _job_owners(acl)
    if owners == _job_owners(current):
        return
    require_job_owner_change(request, job_id)
    if len(owners) != 1:
        raise DatabricksError(
            400,
            "INVALID_PARAMETER_VALUE",
            "An ownership change must leave one job owner",
        )


def create_permissions_router() -> APIRouter:
    router = APIRouter(route_class=SecurityRoute)

    @router.get("/api/2.0/permissions/{object_type}/{object_id}")
    def get_permissions(
        request: Request, object_type: str, object_id: str
    ) -> dict[str, Any]:
        mock = mock_from(request)
        rec = mock.state.permissions.get((object_type, object_id))
        if rec is None:
            raise DatabricksError(
                404, "RESOURCE_DOES_NOT_EXIST", "Permissions not found"
            )
        require_workspace(request, object_type, object_id, "read", payload=rec)
        return rec

    @router.patch("/api/2.0/permissions/{object_type}/{object_id}")
    async def patch_permissions(
        request: Request, object_type: str, object_id: str
    ) -> dict[str, Any]:
        mock = mock_from(request)
        body = await json_object(request, mock.config.max_json_body_bytes)
        key = (object_type, object_id)
        rec = mock.state.permissions.get(key)
        if rec is None:
            raise DatabricksError(
                404, "RESOURCE_DOES_NOT_EXIST", "Permissions not found"
            )
        require_workspace(
            request, object_type, object_id, "manage", payload=rec, fields=tuple(body)
        )
        updates = _patch_updates(
            body, workspace_acl_levels(request, object_type, object_id)
        )
        if updates:
            current = rec.get("access_control_list", ())
            if not isinstance(current, (list, tuple)):
                raise DatabricksError(
                    400, "INVALID_PARAMETER_VALUE", "Invalid stored ACL"
                )
            acl = _merge_acl(current, updates)
            if acl != current:
                if object_type in {"job", "jobs"}:
                    _validate_job_ownership(request, object_id, current, acl)
                rec = {**rec, "access_control_list": acl}
                mock.state.permissions[key] = rec
                mock.state.bump()
        return rec

    return router
