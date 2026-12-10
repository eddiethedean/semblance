"""Representative workspace ACL checks for fixture resources."""

from __future__ import annotations

from typing import Any, Literal

from fastapi import Request

from semblance.security_adapter import (
    authorize_resource,
    reject_resource,
    resource_visible,
    security_context,
)
from semblance_databricks.services.deps import mock_from

Access = Literal["read", "use", "write", "manage"]

_MANAGE = {"CAN_MANAGE", "IS_OWNER"}
_LEVELS: dict[Access, set[str]] = {
    "read": {
        "CAN_VIEW",
        "CAN_READ",
        "CAN_USE",
        "CAN_RUN",
        "CAN_EDIT",
        "CAN_RESTART",
        "CAN_ATTACH_TO",
    }
    | _MANAGE,
    "use": {"CAN_USE", "CAN_RUN", "CAN_EDIT", "CAN_RESTART", "CAN_ATTACH_TO"} | _MANAGE,
    "write": {"CAN_EDIT"} | _MANAGE,
    "manage": _MANAGE,
}
_ALIASES = {"cluster": "clusters", "job": "jobs", "warehouse": "warehouses"}


def resource_key(kind: str, key: str) -> dict[str, Any]:
    return {"resource_kind": _ALIASES.get(kind, kind), "resource_id": key}


def actor(request: Request) -> str | None:
    context = security_context(request)
    if context is None or context.principal.kind == "anonymous":
        return None
    return context.principal.subject


def _enabled(request: Request) -> bool:
    return mock_from(request).config.enforce_workspace_acls


def _is_admin(request: Request) -> bool:
    context = security_context(request)
    return context is not None and "workspace_admin" in context.principal.roles


def _permits(request: Request, kind: str, key: str, access: Access) -> bool:
    if not _enabled(request):
        return True
    context = security_context(request)
    if context is None or context.principal.kind == "anonymous":
        return False
    if _is_admin(request):
        return True
    principal = context.principal
    acl = mock_from(request).state.permissions.get((_ALIASES.get(kind, kind), key), {})
    entries = acl.get("access_control_list", ())
    if not isinstance(entries, (list, tuple)):
        return False
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        subject_key = (
            "service_principal_name" if principal.kind == "service" else "user_name"
        )
        group = entry.get("group_name")
        if entry.get(subject_key) != principal.subject and (
            not isinstance(group, str) or group not in principal.groups
        ):
            continue
        level = entry.get("permission_level")
        if isinstance(level, str) and level in _LEVELS[access]:
            return True
        levels = entry.get("all_permissions", ())
        if isinstance(levels, (list, tuple)) and any(
            isinstance(item, dict)
            and isinstance(value := item.get("permission_level"), str)
            and value in _LEVELS[access]
            for item in levels
        ):
            return True
    return False


def workspace_visible(request: Request, kind: str, key: str, payload: object) -> bool:
    return resource_visible(request, payload) and _permits(request, kind, key, "read")


def require_workspace(
    request: Request,
    kind: str,
    key: str,
    access: Access,
    *,
    payload: object | None = None,
    fields: tuple[str, ...] = (),
) -> None:
    authorize_resource(
        request, resource_key(kind, key) if payload is None else payload, fields=fields
    )
    if not _permits(request, kind, key, access):
        reject_resource(request, 403, "workspace_acl", key)


def require_result_owner(request: Request, owner: str | None) -> None:
    if _enabled(request) and not _is_admin(request):
        if owner is None or owner != actor(request):
            reject_resource(request, 403, "result_owner")


def creator_acl(request: Request) -> list[dict[str, Any]]:
    context = security_context(request)
    if actor(request) is None or context is None:
        return []
    principal = context.principal
    field = "service_principal_name" if principal.kind == "service" else "user_name"
    return [
        {
            field: principal.subject,
            "all_permissions": [{"permission_level": "CAN_MANAGE"}],
        }
    ]
