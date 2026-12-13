"""
Endpoint registration and FastAPI app creation.

SemblanceAPI collects GET and POST routes with input/output models and exports
a FastAPI application. Input models validate requests (query params, body, path);
output models define response shapes. Endpoint handlers are optional—Semblance
generates responses from schemas and link metadata.
"""

from collections.abc import Callable, Coroutine, Sequence
from typing import Any, Self, TypeVar, Unpack, cast, get_origin
from uuid import uuid4

from fastapi import FastAPI, HTTPException, Request, params
from fastapi.encoders import jsonable_encoder
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from fastapi.routing import APIRoute
from pydantic import (
    BaseModel,
    TypeAdapter,
    ValidationError,
)
from starlette.routing import compile_path

from semblance._collections import (
    ItemIdentity,
    ItemLookup,
    collection_identities,
    item_identity,
)
from semblance._dependency_body import observing_handler
from semblance._endpoint import _OMITTED, EndpointOptions, _Omitted
from semblance._endpoint import EndpointSpec as EndpointSpec
from semblance._execution import (
    Simulation,
    authorize_fields,
    authorize_resource,
    read_item,
    request_security,
    stored_list,
)
from semblance._oauth_dependency import OAuthGuard, install_oauth_openapi
from semblance._registration import compile_endpoint
from semblance._route_signature import (
    patch_request_schema,
)
from semblance._routing import (
    dependency_graph,
    legacy_path_params,
    matched_api_route,
    matching_get_route,
    openapi_path,
    stateful_item_path,
)
from semblance.config import SemblanceConfig, load_config
from semblance.errors import ErrorCase, ScenarioStep
from semblance.factory import (
    validate_response,
)
from semblance.oauth import OAuthEngine
from semblance.pagination import (
    DEFAULT_MAX_GENERATION_ATTEMPTS,
    PageSlice,
    PageTable,
    PaginatedResponse,
    is_page_slice_output,
)
from semblance.rate_limit import RateLimiter
from semblance.security import (
    SecurityContext,
    SecurityError,
    SecurityProfile,
    SecurityRuntime,
    _patch_guard_security,
    _policy_selection,
    _requires_resource,
)
from semblance.security_controls import ControlDenied
from semblance.state import StatefulStore, _ids_match
from semblance.validation import duplicate_endpoint_error, validate_specs


class _UnprocessableEntityResponse(BaseModel):
    """List generation and request-validation error response shapes."""

    detail: str | list[dict[str, Any]]


class _ConfiguredUnprocessableEntityResponse(BaseModel):
    """A 422 whose detail can also come from a configured error or scenario."""

    detail: Any


_Declaration = TypeVar("_Declaration", bound=Callable[..., Any])


class SemblanceAPI:
    """
    Core API builder. Register endpoints with input/output models;
    endpoint bodies are optional and ignored.

    Args:
        seed: Optional seed for deterministic random generation.
        stateful: If True, POST responses are stored and GET list endpoints
            return stored instances instead of generating new ones.
        validate_responses: If True, generated responses are validated against
            the output model (for development/CI; adds overhead).
        validate_links: If True, at as_fastapi() validate that link bindings
            (FromInput, DateRangeFrom, etc.) reference existing input/output
            fields; raise ValueError with details if not. Default False for
            backward compatibility.
        verbose_errors: If True, stateful 404 responses include collection path
            and id field/value in the detail, except on operations with concealment.
        max_generation_attempts: Maximum models generated for a list response,
            including filter_by oversampling. Defaults to 1000 and can also be
            set in configuration.
        security_profile: Opt-in fixture credentials and route security policies.
        config_path: Optional configuration file. Omitted or None boolean
            options inherit its values; explicit True or False overrides them.
            Without a file, boolean options default to False.
    """

    def __init__(
        self,
        seed: int | None = None,
        stateful: bool | None = None,
        validate_responses: bool | None = None,
        validate_links: bool | None = None,
        verbose_errors: bool | None = None,
        config_path: str | None = None,
        list_count: int | None = None,
        max_generation_attempts: int | None = None,
        security_profile: SecurityProfile | None = None,
    ) -> None:
        self._specs: list[EndpointSpec] = []
        self._security_profile = security_profile
        cfg = load_config(config_path) if config_path is not None else SemblanceConfig()
        self._seed = seed if seed is not None else cfg.seed
        _stateful = cfg.stateful if stateful is None else stateful
        self._store = StatefulStore() if _stateful else None
        self._validate_responses = (
            cfg.validate_responses if validate_responses is None else validate_responses
        )
        self._validate_links = (
            cfg.validate_links if validate_links is None else validate_links
        )
        self._verbose_errors = (
            cfg.verbose_errors if verbose_errors is None else verbose_errors
        )
        self._default_list_count = cfg.list_count if list_count is None else list_count
        self._max_generation_attempts = (
            cfg.max_generation_attempts
            if max_generation_attempts is None
            else max_generation_attempts
        )
        if (
            type(self._max_generation_attempts) is not int
            or self._max_generation_attempts <= 0
        ):
            raise ValueError("max_generation_attempts must be a positive integer")
        self._middleware: list[tuple[type[Any], dict[str, Any]]] = []
        self._scenario_index: dict[tuple[str, str], int] = {}
        self._rate_limiter = RateLimiter()

    @classmethod
    def from_config(
        cls,
        config_path: str | None = None,
        **kwargs: Any,
    ) -> Self:
        """Build a SemblanceAPI with defaults from config. Keyword args override config."""
        cfg = load_config(config_path)
        # Constructors that forward **kwargs may still use the older signature.
        if cfg.max_generation_attempts != DEFAULT_MAX_GENERATION_ATTEMPTS:
            kwargs.setdefault("max_generation_attempts", cfg.max_generation_attempts)
        return cls(
            seed=kwargs.pop("seed", cfg.seed),
            stateful=kwargs.pop("stateful", cfg.stateful),
            validate_responses=kwargs.pop("validate_responses", cfg.validate_responses),
            validate_links=kwargs.pop(
                "validate_links", getattr(cfg, "validate_links", False)
            ),
            verbose_errors=kwargs.pop(
                "verbose_errors", getattr(cfg, "verbose_errors", False)
            ),
            list_count=kwargs.pop("list_count", cfg.list_count),
            **kwargs,
        )

    def get_endpoint_specs(self) -> list[EndpointSpec]:
        """Return a copy of the registered endpoint specs (for plugins/tooling)."""
        return list(self._specs)

    def get_spec(self, path: str, method: str) -> EndpointSpec | None:
        """Return the endpoint spec for (path, method), or None if not found."""
        for spec in self._specs:
            if spec.path == path and method.upper() in spec.methods:
                return spec
        return None

    def clear_store(self, path: str | None = None) -> None:
        """Clear the stateful store. Only available when stateful=True."""
        if self._store is not None:
            self._store.clear(path)

    def get(
        self,
        path: str,
        *,
        input: type[BaseModel] | _Omitted = _OMITTED,
        output: type | _Omitted = _OMITTED,
        response_model: type | None | _Omitted = _OMITTED,
        status_code: int | None = None,
        dependencies: Sequence[params.Depends] = (),
        list_count: int | str | None = None,
        seed_from: str | None = None,
        error_rate: float = 0,
        error_codes: list[int] | None = None,
        latency_ms: float = 0,
        jitter_ms: float = 0,
        filter_by: str | None = None,
        rate_limit: float | None = None,
        summary: str | None = None,
        description: str | None = None,
        tags: list[str] | None = None,
        bearer_tokens: Sequence[str] | None = None,
        errors: Sequence[ErrorCase] | None = None,
        scenario: Sequence[ScenarioStep] | None = None,
        page_table: PageTable | None = None,
        oauth: OAuthEngine | None = None,
    ) -> Callable[[_Declaration], _Declaration]:
        """
        Register a GET endpoint. Declare path and query inputs and the generated response in the signature.
        Use `input=` and `output=` to supply models explicitly.

        Usage:
            @api.get("/users", input=UserQuery, output=list[User])
            def users():
                pass
        """
        return self._register(
            path,
            "GET",
            input,
            output,
            list_count=list_count,
            seed_from=seed_from,
            error_rate=error_rate,
            error_codes=error_codes,
            latency_ms=latency_ms,
            jitter_ms=jitter_ms,
            filter_by=filter_by,
            rate_limit=rate_limit,
            summary=summary,
            description=description,
            tags=tags,
            bearer_tokens=bearer_tokens,
            oauth=oauth,
            response_model=response_model,
            status_code=status_code,
            dependencies=dependencies,
            errors=errors,
            scenario=scenario,
            page_table=page_table,
        )

    def post(
        self,
        path: str,
        *,
        input: type[BaseModel] | _Omitted = _OMITTED,
        output: type | _Omitted = _OMITTED,
        response_model: type | None | _Omitted = _OMITTED,
        status_code: int | None = None,
        dependencies: Sequence[params.Depends] = (),
        list_count: int | str | None = None,
        seed_from: str | None = None,
        error_rate: float = 0,
        error_codes: list[int] | None = None,
        latency_ms: float = 0,
        jitter_ms: float = 0,
        filter_by: str | None = None,
        rate_limit: float | None = None,
        summary: str | None = None,
        description: str | None = None,
        tags: list[str] | None = None,
        bearer_tokens: Sequence[str] | None = None,
        errors: Sequence[ErrorCase] | None = None,
        scenario: Sequence[ScenarioStep] | None = None,
        page_table: PageTable | None = None,
        oauth: OAuthEngine | None = None,
    ) -> Callable[[_Declaration], _Declaration]:
        """
        Register a POST endpoint. Declare HTTP inputs and the generated response in the signature.
        Use `input=` and `output=` to supply models explicitly.

        Usage:
            @api.post("/users", input=CreateUserRequest, output=User)
            def create_user():
                pass
        """
        return self._register(
            path,
            "POST",
            input,
            output,
            list_count=list_count,
            seed_from=seed_from,
            error_rate=error_rate,
            error_codes=error_codes,
            latency_ms=latency_ms,
            jitter_ms=jitter_ms,
            filter_by=filter_by,
            rate_limit=rate_limit,
            summary=summary,
            description=description,
            tags=tags,
            bearer_tokens=bearer_tokens,
            oauth=oauth,
            response_model=response_model,
            status_code=status_code,
            dependencies=dependencies,
            errors=errors,
            scenario=scenario,
            page_table=page_table,
        )

    def put(
        self,
        path: str,
        *,
        input: type[BaseModel] | _Omitted = _OMITTED,
        output: type | _Omitted = _OMITTED,
        response_model: type | None | _Omitted = _OMITTED,
        status_code: int | None = None,
        dependencies: Sequence[params.Depends] = (),
        list_count: int | str | None = None,
        seed_from: str | None = None,
        error_rate: float = 0,
        error_codes: list[int] | None = None,
        latency_ms: float = 0,
        jitter_ms: float = 0,
        filter_by: str | None = None,
        rate_limit: float | None = None,
        summary: str | None = None,
        description: str | None = None,
        tags: list[str] | None = None,
        bearer_tokens: Sequence[str] | None = None,
        errors: Sequence[ErrorCase] | None = None,
        scenario: Sequence[ScenarioStep] | None = None,
        page_table: PageTable | None = None,
        oauth: OAuthEngine | None = None,
    ) -> Callable[[_Declaration], _Declaration]:
        """
        Register a PUT endpoint. Declare HTTP inputs and the generated response in the signature.
        Use `input=` and `output=` to supply models explicitly.

        Usage:
            @api.put("/users/{id}", input=UpdateUserRequest, output=User)
            def update_user():
                pass
        """
        return self._register(
            path,
            "PUT",
            input,
            output,
            list_count=list_count,
            seed_from=seed_from,
            error_rate=error_rate,
            error_codes=error_codes,
            latency_ms=latency_ms,
            jitter_ms=jitter_ms,
            filter_by=filter_by,
            rate_limit=rate_limit,
            summary=summary,
            description=description,
            tags=tags,
            bearer_tokens=bearer_tokens,
            oauth=oauth,
            response_model=response_model,
            status_code=status_code,
            dependencies=dependencies,
            errors=errors,
            scenario=scenario,
            page_table=page_table,
        )

    def patch(
        self,
        path: str,
        *,
        input: type[BaseModel] | _Omitted = _OMITTED,
        output: type | _Omitted = _OMITTED,
        response_model: type | None | _Omitted = _OMITTED,
        status_code: int | None = None,
        dependencies: Sequence[params.Depends] = (),
        list_count: int | str | None = None,
        seed_from: str | None = None,
        error_rate: float = 0,
        error_codes: list[int] | None = None,
        latency_ms: float = 0,
        jitter_ms: float = 0,
        filter_by: str | None = None,
        rate_limit: float | None = None,
        summary: str | None = None,
        description: str | None = None,
        tags: list[str] | None = None,
        bearer_tokens: Sequence[str] | None = None,
        errors: Sequence[ErrorCase] | None = None,
        scenario: Sequence[ScenarioStep] | None = None,
        page_table: PageTable | None = None,
        oauth: OAuthEngine | None = None,
    ) -> Callable[[_Declaration], _Declaration]:
        """
        Register a PATCH endpoint. Declare HTTP inputs and the generated response in the signature.
        Use `input=` and `output=` to supply models explicitly.

        Usage:
            @api.patch("/users/{id}", input=PatchUserRequest, output=User)
            def patch_user():
                pass
        """
        return self._register(
            path,
            "PATCH",
            input,
            output,
            list_count=list_count,
            seed_from=seed_from,
            error_rate=error_rate,
            error_codes=error_codes,
            latency_ms=latency_ms,
            jitter_ms=jitter_ms,
            filter_by=filter_by,
            rate_limit=rate_limit,
            summary=summary,
            description=description,
            tags=tags,
            bearer_tokens=bearer_tokens,
            oauth=oauth,
            response_model=response_model,
            status_code=status_code,
            dependencies=dependencies,
            errors=errors,
            scenario=scenario,
            page_table=page_table,
        )

    def delete(
        self,
        path: str,
        *,
        input: type[BaseModel] | _Omitted = _OMITTED,
        output: type | None | _Omitted = _OMITTED,
        response_model: type | None | _Omitted = _OMITTED,
        status_code: int | None = None,
        dependencies: Sequence[params.Depends] = (),
        rate_limit: float | None = None,
        summary: str | None = None,
        description: str | None = None,
        tags: list[str] | None = None,
        bearer_tokens: Sequence[str] | None = None,
        errors: Sequence[ErrorCase] | None = None,
        scenario: Sequence[ScenarioStep] | None = None,
        page_table: PageTable | None = None,
        oauth: OAuthEngine | None = None,
    ) -> Callable[[_Declaration], _Declaration]:
        """
        Register a DELETE endpoint. Use `status_code=204` with `-> None` for
        an empty response when inferring the models. Existing declarations with
        explicit `input=` keep their optional JSON body and default to 204 when
        output is omitted.

        Usage:
            @api.delete("/users/{id}", input=DeleteUserQuery)
            def delete_user():
                pass
        """
        return self._register(
            path,
            "DELETE",
            input,
            output,
            list_count=1,
            seed_from=None,
            error_rate=0,
            error_codes=None,
            latency_ms=0,
            jitter_ms=0,
            filter_by=None,
            rate_limit=rate_limit,
            summary=summary,
            description=description,
            tags=tags,
            bearer_tokens=bearer_tokens,
            oauth=oauth,
            response_model=response_model,
            status_code=status_code,
            dependencies=dependencies,
            errors=errors,
            scenario=scenario,
            page_table=page_table,
        )

    def _register(
        self,
        path: str,
        method: str,
        input_model: type[BaseModel] | _Omitted,
        output: type | None | _Omitted,
        *,
        response_model: type | None | _Omitted,
        status_code: int | None,
        dependencies: Sequence[params.Depends],
        **options: Unpack[EndpointOptions],
    ) -> Callable[[_Declaration], _Declaration]:
        def decorator(func: _Declaration) -> _Declaration:
            spec = compile_endpoint(
                path,
                method,
                func,
                input_model,
                output,
                response_model=response_model,
                status_code=status_code,
                dependencies=dependencies,
                profile=self._security_profile,
                stateful=self._store is not None,
                **options,
            )
            self._specs.append(spec)
            return func

        return decorator

    def add_middleware(self, middleware_class: type[Any], **kwargs: Any) -> None:
        """Register a FastAPI/Starlette middleware. First added is outermost."""
        self._middleware.append((middleware_class, kwargs))

    def mount_into(self, app: FastAPI, path_prefix: str = "/") -> FastAPI:
        """Mount and return the child FastAPI app that serves these routes."""
        sub_app = self.as_fastapi()
        prefix = path_prefix.rstrip("/") or "/"
        app.mount(prefix, sub_app)
        return sub_app

    def _collection_identity_errors(self) -> list[str]:
        try:
            collection_identities(self._specs, stateful=self._store is not None)
        except ValueError as exc:
            return [str(exc)]
        return []

    def as_fastapi(self) -> FastAPI:
        """Build and return a FastAPI application with all registered endpoints."""
        if self._validate_links:
            link_errors = validate_specs(self._specs)
            if link_errors:
                raise ValueError("Link validation failed:\n" + "\n".join(link_errors))
        collection_ids = collection_identities(
            self._specs, stateful=self._store is not None
        )
        app = FastAPI()
        for mw_class, mw_kwargs in reversed(self._middleware):
            app.add_middleware(cast(Any, mw_class), **mw_kwargs)
        if self._security_profile is not None:
            self._install_security(app, self._security_profile)
        simulation = Simulation(
            seed=self._seed,
            default_list_count=self._default_list_count,
            max_generation_attempts=self._max_generation_attempts,
            rate_limiter=self._rate_limiter,
            scenario_index=self._scenario_index,
        )
        seen: set[tuple[str, str]] = set()
        for spec in self._specs:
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

        for spec in self._specs:
            for method in spec.methods:
                if error := duplicate_endpoint_error(seen, spec.path, method):
                    raise ValueError(error)
                self._register_handler(
                    app, spec, collection_ids.get(spec.path), simulation
                )

        bindings = {
            (spec.methods[0], openapi_path(spec.path)): spec._binding
            for spec in self._specs
            if spec._binding is not None
        }
        if bindings:
            original_openapi = app.openapi

            def openapi() -> dict[str, Any]:
                document = patch_request_schema(original_openapi(), bindings)
                paths = document.get("paths", {})
                for (method, path), binding in bindings.items():
                    operation = paths.get(path, {}).get(method.lower())
                    if operation is not None:
                        _patch_guard_security(operation, binding.graph)
                return document

            app.openapi = openapi  # type: ignore[method-assign]
        app.state._semblance_inferred = {
            f"{spec.methods[0]} {openapi_path(spec.path)}"
            for spec in self._specs
            if spec._binding is not None and spec._binding.inferred
        }
        install_oauth_openapi(app)
        return app

    def _install_security(self, app: FastAPI, profile: SecurityProfile) -> None:
        operations = {
            f"{method} {spec.path}": spec
            for spec in self._specs
            for method in spec.methods
        }
        unknown = (
            profile.operations.keys() | profile.scenarios.keys()
        ) - operations.keys()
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
                return JSONResponse(
                    {"detail": "Invalid request input"}, status_code=422
                )
            return await request_validation_exception_handler(request, exc)

        app.router.route_class = ProfileRoute
        runtime.openapi_security(
            app,
            applies_to=lambda method, path: f"{method} {path}" in operations,
            route_templates={
                (method, openapi_path(spec.path)): spec.path
                for spec in self._specs
                for method in spec.methods
            },
        )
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

    def _route_response(
        self,
        spec: EndpointSpec,
        request: Request,
        value: BaseModel | list[BaseModel],
        *,
        serialize: bool = False,
        lookup: ItemLookup | None = None,
    ) -> BaseModel | list[BaseModel] | JSONResponse:
        annotation = spec.output_annotation
        assert annotation is not None
        security = request_security(request)
        if security is not None:
            runtime, context = security
            if (
                spec.page_table is None
                and isinstance(value, PageSlice)
                and _requires_resource(context.policy)
            ):
                items = [
                    item
                    for item in value.items
                    if runtime.visible(context, resource=item)
                ]
                if not items or len(items) != len(value.items):
                    # The generated token has no declared next page to check.
                    filtered = value.model_copy(
                        update={"items": items, "next_page_token": None}
                    )
                    try:
                        value = type(value).model_validate(
                            filtered.model_dump(by_alias=True, round_trip=True)
                        )
                    except ValidationError:
                        runtime.reject(context, 500, "invalid_filtered_page")
                    if value.items != items or value.next_page_token is not None:
                        runtime.reject(context, 500, "invalid_filtered_page")
            if context.policy is not None and context.policy.response_projections:
                try:
                    validate_response(annotation, value)
                except ValidationError:
                    runtime.reject(context, 500, "invalid_source_response")
                items_field = (
                    "items"
                    if isinstance(value, (PaginatedResponse, PageSlice))
                    else None
                )
                result = runtime.project(context, value, items_field=items_field)
                payload = jsonable_encoder(result)
                if lookup is not None and isinstance(value, BaseModel):
                    self._verify_public_collection_id(
                        request, value, lookup, result, payload
                    )
                return JSONResponse(
                    payload,
                    status_code=spec.status_code,
                    headers={"Cache-Control": "private, no-store"},
                )
        if self._validate_responses:
            validate_response(annotation, value)
        if serialize:
            adapter: TypeAdapter[Any] = TypeAdapter(annotation)
            validated = adapter.validate_python(value, from_attributes=True)
            payload = adapter.dump_python(validated, mode="json", by_alias=True)
            if lookup is not None and isinstance(value, BaseModel):
                self._verify_public_collection_id(
                    request, value, lookup, validated, payload
                )
            return JSONResponse(payload, status_code=spec.status_code)
        return value

    def _openapi_responses(
        self, spec: EndpointSpec, *, serves_stored_list: bool = False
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

    def _route_kwargs(
        self, spec: EndpointSpec, *, serves_stored_list: bool = False
    ) -> dict[str, Any]:
        kwargs: dict[str, Any] = {}
        extra = self._openapi_responses(spec, serves_stored_list=serves_stored_list)
        if self._security_profile is not None:
            policy = self._security_profile.policy_for(f"{spec.methods[0]} {spec.path}")
            if policy is not None:
                extra.setdefault(
                    401, {"description": "Authentication required or invalid"}
                )
                extra.setdefault(403, {"description": "Permission denied"})
                if policy.conceal:
                    extra.setdefault(404, {"description": "Not found"})
            if self._security_profile.controls is not None:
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

    def _read_item(
        self, request: Request, item: ItemIdentity, *, required: bool
    ) -> BaseModel | None:
        assert self._store is not None
        return read_item(
            self._store,
            request,
            item,
            required=required,
            verbose_errors=self._verbose_errors,
        )

    def _verify_collection_id(
        self,
        value: object,
        lookup: ItemLookup,
        *,
        public_segment: str | None = None,
        request: Request | None = None,
    ) -> None:
        reader = lookup.reader
        valid = value is not None and value != ""
        if valid and reader is not None:
            regex, path, convertors = compile_path(reader.path)
            convertor = convertors[lookup.field]
            binding = reader._binding
            assert binding is not None
            try:
                segment = (
                    convertor.to_string(value)
                    if public_segment is None
                    else public_segment
                )
                if public_segment is not None and (
                    not segment or {".", ".."}.intersection(segment.split("/"))
                ):
                    raise ValueError("Serialized ID is not a usable path segment")
                url = path.replace(f"{{{lookup.field}}}", segment)
                if regex.fullmatch(url) is None:
                    raise ValueError("ID does not match the item route")
                if request is not None:
                    matched = matching_get_route(request, url)
                    matched_spec: object = (
                        getattr(matched.endpoint, "__semblance_spec__", None)
                        if isinstance(matched, APIRoute)
                        else None
                    )
                    if matched_spec is not reader or reader.status_code == 204:
                        raise ValueError(
                            "The public URL does not reach the item reader"
                        )
                bound = convertor.convert(segment)
                info = (
                    next(
                        field.field_info
                        for field in binding.graph.path_params
                        if field.name == lookup.field
                    )
                    if binding.inferred
                    else reader.input_model.model_fields.get(lookup.field)
                )
                if info is not None:
                    adapter: TypeAdapter[Any] = TypeAdapter(info.rebuild_annotation())
                    validated = adapter.validate_python(bound)
                    # Legacy handlers look up the converter value directly.
                    if binding.inferred or public_segment is None:
                        bound = validated
                valid = _ids_match(value, bound)
            except (AssertionError, TypeError, ValueError, OverflowError):
                valid = False
            if valid and request is not None:
                item_path = stateful_item_path(reader.path)
                assert item_path is not None
                collection, field = item_path
                if (
                    self._read_item(request, (collection, field, bound), required=False)
                    is not None
                ):
                    raise HTTPException(409, "A record with that ID already exists")
        if not valid:
            kind = "Generated" if public_segment is None else "Serialized"
            raise HTTPException(
                422, f"{kind} ID does not match the item path for {lookup.field!r}"
            )

    def _verify_public_collection_id(
        self,
        request: Request,
        record: BaseModel,
        lookup: ItemLookup,
        exposed: Any,
        payload: Any,
    ) -> None:
        if (
            lookup.reader is None
            or not isinstance(exposed, BaseModel)
            or not isinstance(payload, dict)
        ):
            return
        for name, model_field in type(exposed).model_fields.items():
            # A projection can copy the source ID into a differently named field.
            if name != lookup.field and (
                model_field.validation_alias != lookup.field or hasattr(record, name)
            ):
                continue
            key = (
                model_field.serialization_alias
                if model_field.serialization_alias is not None
                else name
            )
            if key not in payload:
                key = name
                if key not in payload:
                    continue
            public_id = payload[key]
            if isinstance(public_id, bool):
                segment = str(public_id).lower()
            elif isinstance(public_id, (int, float, str)):
                segment = str(public_id)
            else:
                segment = ""
            self._verify_collection_id(
                getattr(record, lookup.field),
                lookup,
                public_segment=segment,
                request=request,
            )

    def _write_record(
        self,
        spec: EndpointSpec,
        request: Request,
        merged: BaseModel,
        seed: int | None,
        supplied: set[str],
        item: ItemIdentity | None,
        lookup: ItemLookup | None,
        simulation: Simulation,
    ) -> BaseModel | list[BaseModel] | JSONResponse:
        store = self._store
        assert store is not None
        method = spec.methods[0]
        with store.lock:
            current = (
                self._read_item(request, item, required=True)
                if item and method == "PATCH"
                else None
            )
            record = simulation.generate(spec, request, merged, seed)
            if isinstance(record, list) or (item is None and method != "POST"):
                if item is not None and method != "POST":
                    raise TypeError(f"{method} response must be a single model")
                if isinstance(record, BaseModel):
                    authorize_resource(request, record)
                return self._route_response(spec, request, record)
            if item is not None:
                collection, field, value = item
                if field in type(record).model_fields or (
                    method != "PATCH" and "id" in type(record).model_fields
                ):
                    try:
                        record = store.with_id(record, field, value)
                    except ValidationError as exc:
                        if spec._legacy_models:
                            raise
                        raise HTTPException(
                            422, "Generated record cannot bind the path ID"
                        ) from exc
                if not spec._legacy_models and not _ids_match(
                    getattr(record, field, None), value
                ):
                    raise HTTPException(
                        422, "Generated record has a different ID from the path"
                    )
                if method == "PUT":
                    current = self._read_item(request, item, required=False)
            else:
                collection, field, value = (
                    spec.path,
                    lookup.field if lookup else "id",
                    None,
                )
            if current is None:
                record = store.prepare(record, field if item is None else "id")
            if lookup is not None:
                self._verify_collection_id(getattr(record, lookup.field, None), lookup)
            if (
                method == "POST"
                and not spec._legacy_models
                and (item is not None or lookup is not None)
            ):
                identity = getattr(record, field, None)
                if (
                    self._read_item(
                        request, (collection, field, identity), required=False
                    )
                    is not None
                ):
                    raise HTTPException(409, "A record with that ID already exists")
            authorize_resource(request, record)
            if current is not None and method in {"PUT", "PATCH"}:
                authorize_fields(request, supplied, current=current, replacement=record)
            response = self._route_response(
                spec, request, record, serialize=True, lookup=lookup
            )
            if current is None:
                store.append(collection, record)
            else:
                store.update(collection, value, record, field)
            return response

    def _register_handler(
        self,
        app: FastAPI,
        spec: EndpointSpec,
        lookup: ItemLookup | None,
        simulation: Simulation,
    ) -> None:
        binding = spec._binding
        assert binding is not None
        method = spec.methods[0]
        store = self._store
        serves_stored_list = (
            method == "GET"
            and store is not None
            and spec.page_table is None
            and get_origin(spec.output_annotation) is list
        )

        async def handler(**values: Any) -> BaseModel | list[BaseModel] | Response:
            request = values.pop(binding.request_name)
            merged, seed, supplied = await simulation.prepare(spec, request, values)
            if serves_stored_list:
                assert store is not None
                return self._route_response(
                    spec, request, stored_list(store, spec, request, merged)
                )
            item = (
                item_identity(spec, merged, request.path_params)
                if store is not None
                else None
            )
            if method == "GET" and item is not None and spec.status_code != 204:
                record = self._read_item(request, item, required=True)
                assert record is not None
                return self._route_response(spec, request, record)
            if method == "DELETE" and item is not None:
                assert store is not None
                collection, field, value = item
                with store.lock:
                    self._read_item(request, item, required=True)
                    store.remove(collection, value, field)
                return Response(status_code=204)
            if spec.status_code == 204:
                security = request_security(request)
                if security is not None and _requires_resource(security[1].policy):
                    authorize_resource(request, merged)
                return Response(status_code=204)
            if store is not None and method in {"POST", "PUT", "PATCH"}:
                return self._write_record(
                    spec, request, merged, seed, supplied, item, lookup, simulation
                )
            generated = simulation.generate(spec, request, merged, seed)
            if isinstance(generated, BaseModel) and (
                method != "GET"
                or not isinstance(generated, (PaginatedResponse, PageSlice))
            ):
                authorize_resource(request, generated)
            return self._route_response(spec, request, generated)

        handler.__signature__ = binding.signature  # type: ignore[attr-defined]
        handler.__semblance_spec__ = spec  # type: ignore[attr-defined]
        if binding.inferred:
            handler.__name__ = getattr(
                spec.handler, "__name__", type(spec.handler).__name__
            )
        kwargs = self._route_kwargs(spec, serves_stored_list=serves_stored_list)
        if (
            method == "POST"
            and store is not None
            and not spec._legacy_models
            and (lookup is not None or stateful_item_path(spec.path) is not None)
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
