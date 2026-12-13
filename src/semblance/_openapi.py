"""Apply Semblance schema metadata and render an app's effective mount."""

from collections.abc import Callable, Mapping, Sequence
from contextvars import ContextVar
from copy import deepcopy
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from starlette.routing import Route

from semblance._endpoint import EndpointSpec
from semblance._oauth_dependency import OAuthGuard
from semblance._route_signature import patch_request_schema
from semblance._routing import api_routes, dependency_graph, openapi_path
from semblance.security import (
    SecurityProfile,
    SecurityRuntime,
    _and_requirements,
    _guard_requirements,
    _patch_guard_security,
    _policy_selection,
)


def install_openapi(
    app: FastAPI,
    specs: Sequence[EndpointSpec],
    runtime: SecurityRuntime | None,
) -> None:
    """Compose generated route documentation before rendering mount-specific URLs."""
    original = app.openapi
    bindings = {
        (spec.methods[0], openapi_path(spec.path)): spec._binding
        for spec in specs
        if spec._binding is not None
    }
    route_templates = {
        (method, openapi_path(spec.path)): spec.path
        for spec in specs
        for method in spec.methods
    }
    operations = {(method, spec.path) for spec in specs for method in spec.methods}
    request_root: ContextVar[str | None] = ContextVar(
        "semblance_openapi_root", default=None
    )

    def openapi() -> dict[str, Any]:
        document = original()
        if runtime is not None:
            apply_security_schema(
                document,
                app,
                runtime.profile,
                applies_to=lambda method, path: (method, path) in operations,
                route_templates=route_templates,
            )
        patch_request_schema(document, bindings)
        paths = document.get("paths", {})
        for (method, path), binding in bindings.items():
            operation = paths.get(path, {}).get(method.lower())
            if operation is not None:
                _patch_guard_security(operation, binding.graph)
        return _render_mount(document, app, request_root.get())

    async def openapi_http(request: Request) -> JSONResponse:
        token = request_root.set(request.scope.get("root_path", ""))
        try:
            return JSONResponse(app.openapi())
        finally:
            request_root.reset(token)

    app.openapi = openapi  # type: ignore[method-assign]
    for index, route in enumerate(app.routes):
        if (
            isinstance(route, Route)
            and route.path == app.openapi_url
            and route.name == "openapi"
        ):
            app.routes[index] = Route(
                route.path,
                openapi_http,
                name=route.name,
                methods=route.methods,
                include_in_schema=False,
            )
            break


def _render_mount(
    document: dict[str, Any], app: FastAPI, root: str | None
) -> dict[str, Any]:
    root = (root if root is not None else app.root_path).rstrip("/")
    if not root:
        return document

    result = deepcopy(document)
    if app.root_path_in_servers:
        result["servers"] = [
            {"url": root},
            *(
                server
                for server in result.get("servers", [])
                if server.get("url") != root
            ),
        ]
    schemes = result.get("components", {}).get("securitySchemes", {})
    for route in api_routes(app.routes):
        for node in dependency_graph(route.dependant):
            guard = node.call
            if isinstance(guard, OAuthGuard):
                for flow in (
                    schemes.get(guard.scheme_name, {}).get("flows", {}).values()
                ):
                    for property_name in ("tokenUrl", "authorizationUrl"):
                        url = flow.get(property_name)
                        if isinstance(url, str):
                            # Multiple operations may share this guard.
                            original = (
                                guard.config.token_url
                                if property_name == "tokenUrl"
                                else guard.config.authorization_url
                            )
                            if original is not None:
                                flow[property_name] = root + original
    return result


def apply_security_schema(
    schema: dict[str, Any],
    app: FastAPI,
    profile: SecurityProfile,
    *,
    applies_to: Callable[[str, str], bool] | None,
    route_templates: Mapping[tuple[str, str], str] | None,
) -> None:
    """Document the same effective policy that is used by the matched route."""
    profiles: dict[str, Any] = {}
    for name, scheme in profile.schemes.items():
        generated = scheme.schema()
        if generated is not None:
            profiles[name] = generated
    schemas = schema.setdefault("components", {}).setdefault("securitySchemes", {})
    for name, generated in profiles.items():
        if name in schemas and schemas[name] != generated:
            raise TypeError(f"conflicting OpenAPI security scheme {name!r}")
        schemas[name] = generated
    routes = {
        (method, route.path_format): route
        for route in api_routes(app.routes)
        for method in route.methods or ()
    }
    for path, operations in schema.get("paths", {}).items():
        for method, operation in operations.items():
            if method not in {
                "get",
                "post",
                "put",
                "patch",
                "delete",
                "head",
                "options",
                "trace",
            }:
                continue
            verb = method.upper()
            route = routes.get((verb, path))
            template = (route_templates or {}).get(
                (verb, path), route.path if route is not None else path
            )
            if applies_to is not None and not applies_to(verb, template):
                continue
            key = f"{verb} {template}"
            selection = (
                _policy_selection(route.dependant, key) if route is not None else None
            )
            if selection is not None:
                selection.validate(profile, key)
            policy = (
                selection.effective_policy()
                if selection is not None
                else profile.policy_for(key)
            )
            if policy is None:
                continue
            guard_schemas, guards = (
                _guard_requirements(route.dependant) if route is not None else ({}, {})
            )
            for name, generated in guard_schemas.items():
                if name in schemas and schemas[name] != generated:
                    raise TypeError(
                        f"{key}: conflicting OpenAPI security scheme {name!r}"
                    )
            alternatives = policy.alternatives()
            requirements: list[dict[str, list[str]]] = []
            unrepresentable: list[list[str]] = []
            for alternative in alternatives:
                if any(name not in profiles for name in alternative.schemes):
                    unrepresentable.append(list(alternative.schemes))
                    continue
                requirement = {
                    name: sorted(policy.scopes)
                    if profiles[name].get("type") in {"oauth2", "openIdConnect"}
                    else []
                    for name in alternative.schemes
                }
                requirements.append(_and_requirements(requirement, guards))
            if requirements:
                operation["security"] = requirements
            else:
                # An empty array would clear inherited OpenAPI security.
                operation.pop("security", None)
            metadata: dict[str, Any] = {
                "alternatives": [
                    list(requirement.schemes) for requirement in alternatives
                ],
                "scopes": sorted(policy.scopes),
                "roles": sorted(policy.roles),
                "groups": sorted(policy.groups),
                "ownerField": policy.owner_field,
                "tenantField": policy.tenant_field,
                "protectedWriteFields": sorted(policy.write_roles),
                "responseProjections": [
                    {
                        "roles": sorted(projection.roles),
                        "schema": projection.model.model_json_schema(
                            mode="serialization"
                        ),
                    }
                    for projection in policy.response_projections
                ],
            }
            if guards:
                metadata["requiredGuards"] = guards
            operation["x-semblance-security"] = metadata
            if not alternatives:
                metadata["denyAll"] = True
                note = "The Semblance security policy denies all requests to this operation."
            elif unrepresentable:
                metadata["unrepresentableAlternatives"] = unrepresentable
                note = (
                    "Semblance enforces the credential alternatives in "
                    "`x-semblance-security`, including alternatives expressed "
                    "only in that extension."
                )
            else:
                continue
            description = operation.get("description") or ""
            if not description.endswith(note):
                operation["description"] = (
                    f"{description}\n\n{note}" if description else note
                )
    if not schemas:
        schema["components"].pop("securitySchemes", None)
        if not schema["components"]:
            schema.pop("components")
