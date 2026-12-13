"""
Endpoint registration and FastAPI app creation.

SemblanceAPI collects GET and POST routes with input/output models and exports
a FastAPI application. Input models validate requests (query params, body, path);
output models define response shapes. Endpoint handlers are optional—Semblance
generates responses from schemas and link metadata.
"""

from collections.abc import Callable, Sequence
from typing import Any, Self, TypeVar, Unpack

from fastapi import FastAPI, params
from pydantic import BaseModel

from semblance._app import build_app as _build_app
from semblance._collections import collection_identities as _collection_identities
from semblance._endpoint import _OMITTED, _Omitted
from semblance._endpoint import EndpointOptions as _EndpointOptions
from semblance._endpoint import EndpointSpec as EndpointSpec
from semblance._execution import Simulation as _Simulation
from semblance._registration import compile_endpoint as _compile_endpoint
from semblance.authorization import read_bearer_token as read_bearer_token
from semblance.config import SemblanceConfig, load_config
from semblance.errors import ErrorCase, ScenarioStep
from semblance.factory import ListGenerationLimitError as ListGenerationLimitError
from semblance.factory import build_response as build_response
from semblance.factory import validate_response as validate_response
from semblance.oauth import OAuthEngine
from semblance.pagination import (
    DEFAULT_MAX_GENERATION_ATTEMPTS,
    PageTable,
)
from semblance.pagination import PageSlice as PageSlice
from semblance.pagination import PaginatedResponse as PaginatedResponse
from semblance.pagination import is_page_slice_output as is_page_slice_output
from semblance.rate_limit import RateLimiter
from semblance.resolver import get_output_model_for_type as get_output_model_for_type
from semblance.security import SecurityContext as SecurityContext
from semblance.security import SecurityError as SecurityError
from semblance.security import SecurityProfile
from semblance.security import SecurityRuntime as SecurityRuntime
from semblance.security_controls import ControlDenied as ControlDenied
from semblance.state import StatefulStore
from semblance.validation import validate_specs as validate_specs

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
        **options: Unpack[_EndpointOptions],
    ) -> Callable[[_Declaration], _Declaration]:
        def decorator(func: _Declaration) -> _Declaration:
            spec = _compile_endpoint(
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
            _collection_identities(self._specs, stateful=self._store is not None)
        except ValueError as exc:
            return [str(exc)]
        return []

    def as_fastapi(self) -> FastAPI:
        """Build and return a FastAPI application with all registered endpoints."""
        simulation = _Simulation(
            seed=self._seed,
            default_list_count=self._default_list_count,
            max_generation_attempts=self._max_generation_attempts,
            rate_limiter=self._rate_limiter,
            scenario_index=self._scenario_index,
        )
        return _build_app(
            self._specs,
            simulation,
            middleware=self._middleware,
            profile=self._security_profile,
            store=self._store,
            validate_links=self._validate_links,
            validate_responses=self._validate_responses,
            verbose_errors=self._verbose_errors,
        )
