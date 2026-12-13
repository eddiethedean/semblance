"""Assemble FastAPI routes from compiled simulation specs."""

from collections.abc import Callable, Coroutine, Sequence
from functools import partial
from inspect import Parameter
from typing import Any, cast, get_origin
from uuid import uuid4

from fastapi import FastAPI, Request
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from fastapi.routing import APIRoute
from pydantic import BaseModel

from semblance._collections import (
    ItemIdentity,
    ItemLookup,
    check_public_collection_id,
    check_public_item_id,
    collection_identities,
    item_identity,
)
from semblance._dependency_body import observing_handler
from semblance._endpoint import EndpointSpec
from semblance._execution import (
    Simulation,
    authorize_fields,
    authorize_resource,
    read_item,
    request_security,
    stored_list,
)
from semblance._oauth_dependency import OAuthGuard
from semblance._openapi import install_openapi
from semblance._responses import render_response
from semblance._routing import (
    dependency_graph,
    legacy_path_params,
    matched_api_route,
    openapi_path,
    stateful_item_path,
)
from semblance._writes import write_record
from semblance.pagination import (
    PageSlice,
    PaginatedResponse,
    is_page_slice_output,
)
from semblance.security import (
    SecurityContext,
    SecurityError,
    SecurityProfile,
    SecurityRuntime,
    _policy_selection,
    _requires_resource,
)
from semblance.security_controls import ControlDenied
from semblance.state import StatefulStore
from semblance.validation import duplicate_endpoint_error, validate_specs


class _UnprocessableEntityResponse(BaseModel):
    """List generation and request-validation error response shapes."""

    detail: str | list[dict[str, Any]]


class _ConfiguredUnprocessableEntityResponse(BaseModel):
    """A 422 whose detail can also come from a configured error or scenario."""

    detail: Any


def build_app(
    specs: list[EndpointSpec],
    simulation: Simulation,
    *,
    middleware: Sequence[tuple[type[Any], dict[str, Any]]],
    profile: SecurityProfile | None,
    store: StatefulStore | None,
    validate_links: bool,
    validate_responses: bool,
    verbose_errors: bool,
) -> FastAPI:
    """Build and return a FastAPI application with all registered endpoints."""
    if validate_links:
        link_errors = validate_specs(specs)
        if link_errors:
            raise ValueError("Link validation failed:\n" + "\n".join(link_errors))
    collection_ids = collection_identities(specs, stateful=store is not None)
    item_readers = {
        item: spec
        for spec in specs
        if store is not None
        and spec.methods == ["GET"]
        and (item := stateful_item_path(spec.path)) is not None
    }
    app = FastAPI()
    for mw_class, mw_kwargs in reversed(middleware):
        app.add_middleware(cast(Any, mw_class), **mw_kwargs)
    runtime = _install_security(app, profile, specs) if profile is not None else None
    seen: dict[tuple[str, str], str] = {}
    for spec in specs:
        if spec.page_table is None:
            continue
        ann = spec.output_annotation
        if ann is None or (
            get_origin(ann) is not list and not is_page_slice_output(ann)
        ):
            method = spec.methods[0]
            raise ValueError(
                f"{method} {spec.path}: page_table requires "
                "list[Model] or PageSlice[Model]"
            )

    for spec in specs:
        item_route = stateful_item_path(spec.path) if store is not None else None
        for method in spec.methods:
            if error := duplicate_endpoint_error(seen, spec.path, method):
                raise ValueError(error)
            _register_generated_route(
                app,
                spec,
                collection_ids.get(spec.path),
                item_readers.get(item_route) if item_route is not None else None,
                simulation,
                store=store,
                profile=profile,
                validate_responses=validate_responses,
                verbose_errors=verbose_errors,
            )

    app.state._semblance_inferred = {
        f"{spec.methods[0]} {openapi_path(spec.path)}"
        for spec in specs
        if spec._binding is not None and spec._binding.inferred
    }
    install_openapi(app, specs, runtime)
    return app


def _install_security(
    app: FastAPI, profile: SecurityProfile, specs: Sequence[EndpointSpec]
) -> SecurityRuntime:
    operations = {
        f"{method} {spec.path}": spec for spec in specs for method in spec.methods
    }
    unknown = (profile.operations.keys() | profile.scenarios.keys()) - operations.keys()
    if unknown:
        raise ValueError("A security profile refers to an unregistered operation")
    for operation, spec in operations.items():
        policy = profile.policy_for(operation)
        if policy is not None and (spec.oauth is not None or spec.bearer_tokens):
            raise ValueError(
                f"{operation} mixes a security policy with legacy credentials"
            )
    if any(
        scheme.kind == "oauth" and scheme.verifier is None
        for scheme in profile.schemes.values()
    ):
        raise ValueError("Link core OAuth schemes to an issuer with oauth_verifier")

    runtime = SecurityRuntime(profile)
    app.state.security = runtime

    class ProfileRoute(APIRoute):
        def get_route_handler(
            self,
        ) -> Callable[[Request], Coroutine[Any, Any, Response]]:
            handler = super().get_route_handler()
            template = self.path
            dependency_body = not self.dependant.body_params and any(
                node.body_params for node in dependency_graph(self.dependant)
            )

            async def secured(request: Request) -> Response:
                request_id = uuid4().hex
                operation = f"{request.method} {template}"
                selection = _policy_selection(self.dependant, operation)
                await runtime.authenticate(
                    request, operation, request_id=request_id, _selection=selection
                )
                active_handler = handler
                policy = profile.policy_for(operation)
                if dependency_body and policy is not None and policy.write_roles:
                    supplied: set[str] = set()
                    request.state._semblance_dependency_body_fields = supplied
                    active_handler = observing_handler(
                        matched_api_route(request, self), request, supplied
                    )
                response = await active_handler(request)
                response.headers.setdefault("X-Request-ID", request_id)
                return response

            return secured

    @app.exception_handler(SecurityError)
    async def security_error(request: Request, exc: SecurityError) -> JSONResponse:
        context = getattr(request.state, "security_context", None)
        headers = dict(exc.headers)
        if isinstance(context, SecurityContext) and context.request_id:
            headers.setdefault("X-Request-ID", context.request_id)
        return JSONResponse(
            {"detail": exc.detail}, status_code=exc.status_code, headers=headers
        )

    @app.exception_handler(RequestValidationError)
    async def validation_error(
        request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        if hasattr(request.state, "security_context"):
            return JSONResponse({"detail": "Invalid request input"}, status_code=422)
        return await request_validation_exception_handler(request, exc)

    app.router.route_class = ProfileRoute
    if runtime.controls is not None:

        def bound_error(request: Request, error: ControlDenied) -> JSONResponse:
            request_id = uuid4().hex
            runtime.control_error(request, error, request_id)
            failure = SecurityError(error.status, error.reason, error.headers)
            return JSONResponse(
                {"detail": failure.detail},
                status_code=failure.status_code,
                headers={**failure.headers, "X-Request-ID": request_id},
            )

        runtime.controls.wrap(app, formatter=bound_error)
    return runtime


def _register_generated_route(
    app: FastAPI,
    spec: EndpointSpec,
    lookup: ItemLookup | None,
    item_reader: EndpointSpec | None,
    simulation: Simulation,
    *,
    store: StatefulStore | None,
    profile: SecurityProfile | None,
    validate_responses: bool,
    verbose_errors: bool,
) -> None:
    binding = spec._binding
    assert binding is not None
    parameters = binding.signature.parameters
    response_name = f"{binding.request_name}_response"
    while response_name in parameters:
        response_name = f"_{response_name}"
    method = spec.methods[0]
    serves_stored_list = (
        method == "GET"
        and store is not None
        and spec.page_table is None
        and get_origin(spec.output_annotation) is list
    )

    async def execute(
        request: Request, values: dict[str, Any]
    ) -> BaseModel | list[BaseModel] | Response:
        merged, seed, supplied = await simulation.prepare(spec, request, values)
        item: ItemIdentity | None = None

        def read(
            item: ItemIdentity, required: bool, *, exclude: BaseModel | None = None
        ) -> BaseModel | None:
            assert store is not None
            return read_item(
                store,
                request,
                item,
                required=required,
                verbose_errors=verbose_errors,
                exclude=exclude,
            )

        def render(
            value: BaseModel | list[BaseModel],
            serialize: bool = False,
            current: BaseModel | None = None,
        ) -> BaseModel | list[BaseModel] | JSONResponse:
            check_public_id = None
            if serialize:
                if lookup is not None:
                    check_public_id = partial(
                        check_public_collection_id,
                        request,
                        spec.path,
                        lookup,
                        read=read,
                    )
                elif item is not None and not spec._legacy_models:
                    check_public_id = partial(
                        check_public_item_id,
                        request,
                        spec,
                        item_reader,
                        item,
                        read_conflict=partial(read, required=False, exclude=current),
                    )
            return render_response(
                spec,
                request,
                value,
                validate=validate_responses,
                serialize=serialize,
                check_public_id=check_public_id,
            )

        if serves_stored_list:
            assert store is not None
            return render(stored_list(store, spec, request, merged))
        if store is not None:
            item = item_identity(spec, merged, request.path_params)
        if method == "GET" and item is not None and spec.status_code != 204:
            record = read(item, True)
            assert record is not None
            return render(record)
        if method == "DELETE" and item is not None:
            assert store is not None
            with store.lock:
                read(item, True)
                collection, field, value = item
                store.remove(collection, value, field)
            return Response(status_code=204)
        if spec.status_code == 204:
            security = request_security(request)
            if security is not None and _requires_resource(security[1].policy):
                authorize_resource(request, merged)
            return Response(status_code=204)
        if store is not None and method in {"POST", "PUT", "PATCH"}:

            def authorize_replacement(
                current: BaseModel, replacement: BaseModel
            ) -> None:
                authorize_fields(
                    request, supplied, current=current, replacement=replacement
                )

            return write_record(
                store,
                spec,
                item,
                lookup,
                generate=partial(simulation.generate, spec, request, merged, seed),
                read=read,
                authorize=partial(authorize_resource, request),
                authorize_replacement=authorize_replacement,
                render=render,
            )
        generated = simulation.generate(spec, request, merged, seed)
        if isinstance(generated, BaseModel) and (
            method != "GET" or not isinstance(generated, (PaginatedResponse, PageSlice))
        ):
            authorize_resource(request, generated)
        return render(generated)

    async def handler(**values: Any) -> BaseModel | list[BaseModel] | Response:
        request: Request = values.pop(binding.request_name)
        dependency_response: Response = values.pop(response_name)
        result = await execute(request, values)
        if isinstance(result, Response):
            # FastAPI copies dependency headers only when it creates the response.
            existing = {name for name, _ in result.raw_headers}
            result.raw_headers.extend(
                (name, value)
                for name, value in dependency_response.raw_headers
                if name not in existing
            )
        return result

    handler.__signature__ = binding.signature.replace(  # type: ignore[attr-defined]
        parameters=[
            *parameters.values(),
            Parameter(response_name, Parameter.KEYWORD_ONLY, annotation=Response),
        ]
    )
    handler.__semblance_spec__ = spec  # type: ignore[attr-defined]
    if binding.inferred:
        handler.__name__ = getattr(
            spec.handler, "__name__", type(spec.handler).__name__
        )
    kwargs = _route_kwargs(spec, profile, serves_stored_list=serves_stored_list)
    if (
        store is not None
        and not spec._legacy_models
        and (
            method == "POST"
            and (lookup is not None or stateful_item_path(spec.path) is not None)
            or method in {"PUT", "PATCH"}
            and item_reader is not None
        )
    ):
        kwargs.setdefault("responses", {}).setdefault(
            409, {"description": "Record with that ID already exists"}
        )
    app.router.add_api_route(
        spec.path,
        handler,
        methods=[method],
        response_model=spec.response_model,
        status_code=spec.status_code,
        dependencies=binding.dependencies,
        **kwargs,
    )


def _route_kwargs(
    spec: EndpointSpec,
    profile: SecurityProfile | None,
    *,
    serves_stored_list: bool,
) -> dict[str, Any]:
    kwargs: dict[str, Any] = {}
    extra = _openapi_responses(spec, serves_stored_list=serves_stored_list)
    if profile is not None:
        policy = profile.policy_for(f"{spec.methods[0]} {spec.path}")
        if policy is not None:
            extra.setdefault(401, {"description": "Authentication required or invalid"})
            extra.setdefault(403, {"description": "Permission denied"})
            if policy.conceal:
                extra.setdefault(404, {"description": "Not found"})
        if profile.controls is not None:
            for status, description in (
                (413, "Request body too large"),
                (414, "Request target too long"),
                (415, "Unsupported media type"),
                (429, "Rate limit exceeded"),
                (431, "Request headers too large"),
            ):
                extra.setdefault(status, {"description": description})
    if extra:
        kwargs["responses"] = extra
    path_params = [
        {
            "name": name,
            "in": "path",
            "required": True,
            "schema": {"type": "string"},
        }
        for name in legacy_path_params(spec.path)
    ]
    if spec._binding is not None:
        openapi_extra: dict[str, Any] = {}
        if path_params and not spec._binding.inferred:
            openapi_extra["parameters"] = path_params
        body = next(
            (
                field.field_info
                for node in dependency_graph(spec._binding.graph)
                for field in node.body_params
            ),
            None,
        )
        if getattr(body, "embed", False) and (
            examples := getattr(body, "openapi_examples", None)
        ):
            # FastAPI puts the body field inside a synthetic envelope and
            # can drop its operation-level examples in the process.
            openapi_extra["requestBody"] = {
                "content": {"application/json": {"examples": examples}}
            }
        if openapi_extra:
            kwargs["openapi_extra"] = openapi_extra
    if spec.summary is not None:
        kwargs["summary"] = spec.summary
    if spec.description is not None:
        kwargs["description"] = spec.description
    if spec.tags is not None:
        kwargs["tags"] = spec.tags
    return kwargs


def _openapi_responses(
    spec: EndpointSpec, *, serves_stored_list: bool = False
) -> dict[int, dict[str, Any]]:
    """Build OpenAPI response descriptions for rate limit and simulated errors."""
    responses: dict[int, dict[str, Any]] = {}
    if spec.rate_limit is not None and spec.rate_limit > 0:
        responses[429] = {"description": "Rate limit exceeded (simulated)"}
    if spec.error_rate and spec.error_rate > 0 and spec.error_codes:
        for code in spec.error_codes:
            responses[code] = {"description": "Simulated error"}
    if spec.bearer_tokens or spec.oauth is not None:
        responses[401] = {"description": "Unauthorized"}
    if spec._binding is not None and any(
        isinstance(node.call, OAuthGuard)
        for node in dependency_graph(spec._binding.graph)
    ):
        responses[401] = {"description": "Authentication required or invalid"}
        responses[403] = {"description": "Permission denied"}
    if spec.errors:
        for case in spec.errors:
            responses[case.status] = {"description": "Mapped error"}
    if spec.scenario:
        for step in spec.scenario:
            if step.status != 200:
                responses[step.status] = {"description": "Scenario step"}
    if spec.page_table is not None:
        responses[400] = {"description": "Invalid page token"}
    if (
        not serves_stored_list
        and spec.page_table is None
        and spec.output_annotation is not None
        and (
            get_origin(spec.output_annotation) is list
            or (
                isinstance(spec.output_annotation, type)
                and issubclass(spec.output_annotation, PaginatedResponse)
            )
        )
    ):
        description = "List generation limit exceeded"
        if 422 in responses:
            description = (
                f"{responses[422]['description']} or list generation limit exceeded"
            )
        has_configured_detail = any(
            case.status == 422 for case in spec.errors or ()
        ) or any(step.status == 422 for step in spec.scenario or ())
        responses[422] = {
            "description": description,
            "model": (
                _ConfiguredUnprocessableEntityResponse
                if has_configured_detail
                else _UnprocessableEntityResponse
            ),
        }
    return responses
