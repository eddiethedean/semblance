"""FastAPI integration shared by the vendor simulators."""

from __future__ import annotations

import hashlib
import hmac
import json
from collections.abc import Callable, Mapping, Sequence
from typing import Any, Protocol, cast

from fastapi import Request
from fastapi.encoders import jsonable_encoder
from fastapi.routing import APIRoute
from starlette.responses import JSONResponse, Response

from semblance._routing import matched_api_route
from semblance.authorization import authorization_credential
from semblance.security import (
    CredentialEvidence,
    SecurityContext,
    SecurityError,
    SecurityProfile,
    SecurityRuntime,
    _BearerScopeError,
    _policy_selection,
    _requires_resource,
)
from semblance.security_controls import ControlDenied


class AccessToken(Protocol):
    @property
    def subject(self) -> str: ...
    @property
    def client_id(self) -> str: ...
    @property
    def scopes(self) -> tuple[str, ...]: ...
    @property
    def user_authenticated(self) -> bool: ...
    @property
    def credential_id(self) -> str: ...


class TokenResolver(Protocol):
    def resolve_access_token(self, token: str) -> AccessToken | None: ...


class LocalToken(Protocol):
    @property
    def token(self) -> str: ...
    @property
    def scopes(self) -> tuple[str, ...]: ...
    @property
    def subject(self) -> str | None: ...


Verifier = Callable[[Request, SecurityRuntime], CredentialEvidence | None]

_COLLECTION_FIELDS = {
    "data",
    "items",
    "jobs",
    "clusters",
    "warehouses",
    "scopes",
    "secrets",
    "files",
}


def native_verifiers(
    profile: SecurityProfile | None,
    grants: Sequence[LocalToken],
    issuer: TokenResolver | None,
    *,
    scope: str | None = None,
) -> dict[str, Verifier]:
    """Resolve configured personal tokens and native OAuth through profile policy."""
    if profile is None:
        return {}
    local = tuple((i, grant) for i, grant in enumerate(grants) if grant.subject)
    for _, grant in local:
        if grant.subject not in profile.principals:
            raise ValueError("native token references an unknown security principal")
    if len({grant.token for _, grant in local}) != len(local):
        raise ValueError("native security tokens must be unique")
    names = [
        name
        for name, scheme in profile.schemes.items()
        if scheme.kind == "oauth" and scheme.verifier is None
    ]
    if names and not (local or issuer):
        raise ValueError(
            "native OAuth security requires an issuer or a token with a subject"
        )

    def verify(request: Request, runtime: SecurityRuntime) -> CredentialEvidence | None:
        values = request.headers.getlist("authorization")
        if len(values) != 1:
            return None
        token = authorization_credential(values[0], "bearer")
        if not token:
            return None
        for index, grant in local:
            if hmac.compare_digest(grant.token.encode(), token.encode()):
                assert grant.subject is not None
                return CredentialEvidence(
                    subject=grant.subject,
                    credential_id=f"native-token:{index}",
                    scopes=frozenset(grant.scopes),
                )
        access = issuer.resolve_access_token(token) if issuer is not None else None
        if access is None:
            return None
        principal = profile.principals.get(access.subject)
        if principal is None or (principal.kind == "user") != access.user_authenticated:
            return None
        if scope and scope not in access.scopes:
            raise _BearerScopeError()
        return CredentialEvidence(
            subject=access.subject,
            credential_id=access.credential_id,
            scopes=frozenset(access.scopes),
            client_id=access.client_id,
        )

    return dict.fromkeys(names, verify)


def _runtime(request: Request) -> SecurityRuntime | None:
    return cast(
        SecurityRuntime | None, getattr(request.app.state, "security_runtime", None)
    )


def security_context(request: Request) -> SecurityContext | None:
    return cast(
        SecurityContext | None, getattr(request.state, "security_context", None)
    )


class SecurityRoute(APIRoute):
    """Authenticate a matched operation before its handler or body validation."""

    def get_route_handler(self) -> Any:
        handle = super().get_route_handler()

        async def protected(request: Request) -> Response:
            route = matched_api_route(request, self)
            operation = f"{request.method} {route.path}"
            runtime = _runtime(request)
            try:
                selection = _policy_selection(route.dependant, operation)
                if selection is not None:
                    selection.validate(
                        runtime.profile
                        if isinstance(runtime, SecurityRuntime)
                        else None,
                        operation,
                    )
            except TypeError as exc:
                raise SecurityError(500, "operation_policy_wiring") from exc
            if runtime is None:
                return await handle(request)
            context = await runtime.authenticate(
                request,
                operation=operation,
                _selection=selection,
                request_id=getattr(request.state, "request_id", None),
                verifiers=getattr(request.app.state, "security_verifiers", {}),
            )
            tenant = getattr(request.app.state, "security_tenant", None)
            if tenant is not None and context.principal.tenant != tenant:
                runtime.reject(context, 403, "workspace_tenant")
            response = await handle(request)
            if selection is not None and 200 <= response.status_code < 300:
                if _requires_resource(context.policy) and not getattr(
                    request.state, "_semblance_resource_authorized", False
                ):
                    runtime.reject(
                        context,
                        404 if context.policy and context.policy.conceal else 403,
                        "resource_context_required",
                    )
                if (
                    context.policy is not None
                    and context.policy.response_projections
                    and response.status_code != 204
                    and not getattr(request.state, "security_resource_projected", False)
                ):
                    runtime.reject(context, 500, "response_projection_required")
            if (
                context.policy is None
                or not context.policy.response_projections
                or getattr(request.state, "security_resource_projected", False)
                or not 200 <= response.status_code < 300
                or not response.headers.get("content-type", "").startswith(
                    "application/json"
                )
            ):
                return response
            payload = json.loads(bytes(response.body))
            items_field = None
            if (
                isinstance(payload, dict)
                and not context.policy.project_whole_response
                and not getattr(request.state, "security_project_whole_response", False)
            ):
                list_fields = [
                    key for key, value in payload.items() if isinstance(value, list)
                ]
                if len(list_fields) == 1 and list_fields[0] in _COLLECTION_FIELDS:
                    items_field = list_fields[0]
            projected = runtime.project(context, payload, items_field=items_field)
            projected_response = JSONResponse(
                jsonable_encoder(projected),
                status_code=response.status_code,
                background=response.background,
            )
            projected_response.raw_headers = [
                (name, value)
                for name, value in response.raw_headers
                if name != b"content-length"
            ] + [
                (name, value)
                for name, value in projected_response.raw_headers
                if name == b"content-length"
            ]
            projected_response.headers.setdefault("cache-control", "private, no-store")
            return projected_response

        return protected


def authorize_resource(
    request: Request, resource: object, *, fields: tuple[str, ...] = ()
) -> None:
    runtime, context = _runtime(request), security_context(request)
    if runtime is not None and context is not None:
        runtime.authorize(context, resource=resource, fields=fields)
        if resource is not None:
            request.state._semblance_resource_authorized = True


def reject_resource(
    request: Request, status: int, reason: str, resource_id: str | None = None
) -> None:
    runtime, context = _runtime(request), security_context(request)
    if runtime is not None and context is not None:
        runtime.reject(context, status, reason, resource_id=resource_id)
    raise SecurityError(status, reason)


async def public_control_error(request: Request) -> ControlDenied | None:
    """Apply pre-authentication controls to OAuth's own public endpoints."""
    runtime = _runtime(request)
    if runtime is None or runtime.controls is None:
        return None
    root = request.scope.get("root_path", "").rstrip("/")
    path = request.scope["path"]
    if root and path.startswith(root + "/"):
        path = path[len(root) :]
    try:
        await runtime.controls.guard(request, f"{request.method} {path}")
    except ControlDenied as exc:
        runtime.control_error(request, exc, getattr(request.state, "request_id", None))
        return exc
    return None


def resource_visible(request: Request, resource: object) -> bool:
    runtime, context = _runtime(request), security_context(request)
    return (
        runtime is None
        or context is None
        or runtime.visible(context, resource=resource)
    )


def project_resource(
    request: Request, payload: Mapping[str, Any], *, mark: bool = True
) -> dict[str, Any]:
    """Project a record before a native adapter wraps it in a response envelope."""
    runtime, context = _runtime(request), security_context(request)
    if (
        runtime is None
        or context is None
        or context.policy is None
        or not context.policy.response_projections
    ):
        return dict(payload)
    if mark:
        request.state.security_resource_projected = True
    projected = runtime.project(context, dict(payload))
    return cast(dict[str, Any], jsonable_encoder(projected))


def security_page(request: Request, resource: str) -> str:
    """Partition cursors by the verified identity and its effective grants."""
    context = security_context(request)
    if context is None:
        return resource
    principal = context.principal
    identity = (
        principal.subject,
        principal.tenant,
        context.client.subject if context.client is not None else None,
        sorted(context.scopes or ()),
        sorted(principal.roles),
        sorted(principal.groups),
        sorted(principal.resource_grants),
    )
    digest = hashlib.sha256(
        json.dumps(identity, separators=(",", ":")).encode()
    ).hexdigest()
    return f"{resource}:policy:{digest}"
