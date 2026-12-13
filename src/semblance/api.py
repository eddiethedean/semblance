"""
Endpoint registration and FastAPI app creation.

SemblanceAPI collects GET and POST routes with input/output models and exports
a FastAPI application. Input models validate requests (query params, body, path);
output models define response shapes. Endpoint handlers are optional—Semblance
generates responses from schemas and link metadata.
"""

import asyncio
import hmac
import random
import re
from collections import deque
from collections.abc import Callable, Coroutine, Sequence
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import dataclass, field, fields, is_dataclass
from enum import Enum
from functools import lru_cache, reduce
from inspect import Signature, signature
from operator import or_
from typing import Annotated, Any, NoReturn, Self, TypeVar, cast, get_args, get_origin
from uuid import uuid4

from fastapi import FastAPI, HTTPException, Request, params
from fastapi.encoders import jsonable_encoder
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from fastapi.routing import APIRoute
from pydantic import (
    AliasChoices,
    AliasPath,
    BaseModel,
    TypeAdapter,
    ValidationError,
    ValidatorFunctionWrapHandler,
    WrapValidator,
)
from pydantic_core import SchemaValidator, core_schema
from starlette.routing import compile_path

from semblance._dependency_body import observing_handler
from semblance._oauth_dependency import OAuthGuard, install_oauth_openapi
from semblance._route_signature import (
    RouteBinding,
    annotation_in,
    model_type,
    patch_request_schema,
    resolve_binding,
)
from semblance._routing import dependency_graph, matched_api_route, matching_get_route
from semblance.authorization import read_bearer_token
from semblance.config import SemblanceConfig, load_config
from semblance.errors import ErrorCase, ScenarioStep
from semblance.factory import (
    ListGenerationLimitError,
    build_response,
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
from semblance.resolver import get_output_model_for_type
from semblance.security import (
    SecurityContext,
    SecurityError,
    SecurityProfile,
    SecurityRuntime,
    _guard_requirements,
    _patch_guard_security,
    _policy_selection,
    _requires_resource,
)
from semblance.security_controls import ControlDenied
from semblance.state import StatefulStore, _ids_match
from semblance.validation import validate_specs

_MISSING_PATH_INPUT = object()
_CAN_DISABLE_PREBUILT = "_use_prebuilt" in signature(SchemaValidator).parameters


@dataclass(frozen=True)
class _NestedResult:
    value: Any
    snapshot: Any
    original_state: Any

    @classmethod
    def capture(cls, value: Any) -> Self:
        original_state = _validation_key(value)
        try:
            snapshot = _copy_validation_value(value, copy_models=True)
        except Exception:
            # Copying is optional. User types may explicitly disallow it.
            snapshot = _MISSING_PATH_INPUT
        return cls(value, snapshot, original_state)

    def replay(self) -> Any:
        # A validator may have returned a canonical instance. Only replace it
        # if an enclosing validator already mutated its initial state.
        if _validation_key(self.value) == self.original_state:
            return self.value
        return self.snapshot


@dataclass
class _PathInput:
    values: dict[str, Any]
    copies: dict[int, Any] = field(default_factory=dict)
    defaults: dict[int, deque[Any]] = field(default_factory=dict)
    nested: dict[tuple[int, int | None, Any], deque[_NestedResult]] = field(
        default_factory=dict
    )
    normalized: dict[str, Any] = field(default_factory=dict)
    body_inputs: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class _PathValidation:
    path: dict[str, Any]
    captured: _PathInput
    record_defaults: bool
    initializing: BaseModel | None


_PATH_VALIDATION: ContextVar[_PathValidation] = ContextVar("_PATH_VALIDATION")


def _path_input_type(model: type[BaseModel], route: str) -> Any:
    _, _, converters = compile_path(route)
    if not converters.keys() & model.model_fields.keys():
        return model

    def capture(value: Any, handler: ValidatorFunctionWrapHandler) -> BaseModel:
        if not isinstance(value, dict):
            return cast(BaseModel, handler(value))
        # Keep the wire input separate from dictionaries that validators may mutate.
        copies: dict[int, Any] = {}
        captured = _PathInput(deepcopy(value, copies), copies)
        instance = _validate_path_input(
            model, value, {}, captured, record_defaults=True
        )
        object.__setattr__(instance, "_semblance_path_input", captured)
        return instance

    return Annotated[model, WrapValidator(capture)]


def _record_normalized_input(value: Any) -> Any:
    # Observe aliases produced by model-level validators before field coercion.
    if isinstance(value, dict):
        _PATH_VALIDATION.get().captured.normalized = dict(value)
    return value


def _path_merge_field(
    name: str, schema: core_schema.CoreSchema
) -> core_schema.CoreSchema:
    def validate(value: Any, handler: ValidatorFunctionWrapHandler) -> Any:
        state = _PATH_VALIDATION.get()
        # Allow a normalizer to parse the URL (e.g. strip an ID prefix).
        # If it instead restores the original body input, the URL wins.
        if (
            name in state.captured.body_inputs
            and value is not _MISSING_PATH_INPUT
            and _validation_key(value) != state.captured.body_inputs[name]
        ):
            return handler(value)
        return handler(state.path[name])

    return core_schema.with_default_schema(
        core_schema.no_info_wrap_validator_function(validate, schema),
        default=_MISSING_PATH_INPUT,
        validate_default=True,
    )


def _copy_validation_value(value: Any, *, copy_models: bool = False) -> Any:
    """Snapshot container contents and retain the identity of opaque values."""
    memo: dict[int, Any] = {}
    visited: set[int] = set()

    def preserve_identity(item: Any) -> None:
        if id(item) in visited:
            return
        visited.add(id(item))
        kind = type(item)
        if kind is dict:
            for key, child in item.items():
                preserve_identity(key)
                preserve_identity(child)
        elif kind in (list, tuple, set, frozenset):
            for child in item:
                preserve_identity(child)
        elif copy_models and isinstance(item, BaseModel):
            preserve_identity(vars(item))
            preserve_identity(item.model_extra)
            preserve_identity(getattr(item, "__pydantic_private__", None))
        elif copy_models and is_dataclass(item) and not isinstance(item, type):
            for field in fields(item):
                preserve_identity(getattr(item, field.name))
        elif kind is not bytearray:
            memo[id(item)] = item

    preserve_identity(value)
    return deepcopy(value, memo)


def _request_default(factory: Callable[..., Any], key: int) -> Callable[..., Any]:
    def resolve(*args: Any) -> Any:
        state = _PATH_VALIDATION.get()
        queue = state.captured.defaults.setdefault(key, deque())
        if not state.record_defaults and queue:
            return queue.popleft()
        value = factory(*args)
        if state.record_defaults:
            queue.append(_copy_validation_value(value))
        return value

    return resolve


def _validation_key(value: Any) -> Any:
    """Compare container state without invoking model serializers or equality."""
    seen: dict[int, int] = {}

    def key(item: Any) -> Any:
        kind = type(item)
        if kind in (str, int, float, bool, bytes, type(None)):
            return kind, item
        if kind is bytearray:
            return kind, bytes(item)
        # Nested models can refer back to their parent through private state.
        if id(item) in seen:
            return "ref", seen[id(item)]
        seen[id(item)] = len(seen)
        if isinstance(item, BaseModel):
            return (
                kind,
                key(vars(item)),
                key(item.model_fields_set),
                key(item.model_extra),
                key(getattr(item, "__pydantic_private__", None)),
            )
        if is_dataclass(item) and not isinstance(item, type):
            return kind, tuple(key(getattr(item, field.name)) for field in fields(item))
        if kind is dict:
            return kind, tuple((key(k), key(v)) for k, v in item.items())
        if kind in (list, tuple):
            return kind, tuple(map(key, item))
        if kind in (set, frozenset):
            return kind, frozenset(map(key, item))
        return kind, id(item)

    return key(value)


def _reuse_nested_input(
    schema: core_schema.CoreSchema, schema_id: int
) -> core_schema.CoreSchema:
    """Reuse native validation results for unchanged nested inputs."""

    def validate(value: Any, handler: ValidatorFunctionWrapHandler) -> Any:
        if not isinstance(value, (dict, list, tuple)):
            return handler(value)

        state = _PATH_VALIDATION.get()
        captured = state.captured
        # Track the original row across filtering or reordering. Dictionaries
        # rebuilt by a before validator have only their normalized content.
        content = _validation_key(value)
        if state.record_defaults:
            counterpart = captured.copies.get(id(value))
            source = id(counterpart) if counterpart is not None else None
            result = handler(value)
            if isinstance(
                result, (BaseModel, dict, list, tuple, set, frozenset)
            ) or is_dataclass(result):
                key = (schema_id, source, content)
                captured.nested.setdefault(key, deque()).append(
                    _NestedResult.capture(result)
                )
            return result

        # The same dictionary may appear more than once, each time with
        # different generated defaults. Consume each result exactly once.
        for source in (id(value), None):
            queue = captured.nested.get((schema_id, source, content))
            if queue:
                result = queue.popleft().replay()
                if result is not _MISSING_PATH_INPUT:
                    return result
                break
        return handler(value)

    return core_schema.no_info_wrap_validator_function(validate, schema)


def _reads_parent_data(node: Any, definitions: dict[str, Any], seen: set[int]) -> bool:
    """Check for validators that can see data from the enclosing model."""
    if isinstance(node, (list, tuple)):
        return any(_reads_parent_data(item, definitions, seen) for item in node)
    if not isinstance(node, dict) or id(node) in seen:
        return False
    seen.add(id(node))
    kind = node.get("type")
    # Pydantic gives field validators a fresh data mapping at these boundaries.
    # Only model-level validators outside them can depend on the enclosing ID.
    if kind in ("model-fields", "dataclass-args", "typed-dict"):
        return False
    if kind == "definition-ref":
        return _reads_parent_data(
            definitions.get(node["schema_ref"]), definitions, seen
        )
    if isinstance(kind, str) and kind.startswith("function-"):
        if node["function"]["type"] != "no-info":
            return True
    if kind == "tagged-union":
        return any(
            _reads_parent_data(choice, definitions, seen)
            for choice in node["choices"].values()
        )
    return any(
        _reads_parent_data(value, definitions, seen)
        for key, value in node.items()
        if key not in {"metadata", "serialization", "config", "default"}
    )


def _nested_input_schema(
    schema: core_schema.CoreSchema, definitions: dict[str, Any]
) -> core_schema.CoreSchema:
    kind = schema["type"]
    schema_id = id(schema)
    if kind == "union":
        # Returning a cached item changes smart-union scoring. Only wrap a
        # collection branch when a JSON collection cannot match another branch.
        choices = schema["choices"]
        branches = [
            choice[0] if isinstance(choice, tuple) else choice for choice in choices
        ]
        scalar_kinds = {"str", "int", "bool", "float", "none", "bytes"}
        candidates = [
            index
            for index, branch in enumerate(branches)
            if branch["type"] not in scalar_kinds
        ]
        if len(candidates) == 1:
            index = candidates[0]
            if branches[index]["type"] in {"list", "tuple", "dict", "set", "frozenset"}:
                rewritten = _nested_input_schema(branches[index], definitions)
                entries = list(choices)
                choice = choices[index]
                entries[index] = (
                    (rewritten, choice[1]) if isinstance(choice, tuple) else rewritten
                )
                schema = {**schema, "choices": entries}
    if kind in {"model", "dataclass", "definition-ref", "union", "tagged-union"}:
        if _reads_parent_data(schema, definitions, set()):
            return schema
        return _reuse_nested_input(schema, schema_id)
    if kind in {"list", "set", "frozenset"}:
        items = schema.get("items_schema")
        if items is not None:
            return {**schema, "items_schema": _nested_input_schema(items, definitions)}
    if kind == "tuple":
        return {
            **schema,
            "items_schema": [
                _nested_input_schema(item, definitions)
                for item in schema["items_schema"]
            ],
        }
    if kind == "dict":
        values = schema.get("values_schema")
        if values is not None:
            return {
                **schema,
                "values_schema": _nested_input_schema(values, definitions),
            }
    if kind in {"nullable", "function-before", "function-after", "function-wrap"}:
        if schema.get("ref") is not None and not _reads_parent_data(
            schema, definitions, set()
        ):
            # Keep the model's own validators inside the reused result.
            return _reuse_nested_input(schema, schema_id)
        return {**schema, "schema": _nested_input_schema(schema["schema"], definitions)}
    return schema


def _path_merge_schema(
    schema: core_schema.CoreSchema, names: frozenset[str]
) -> core_schema.CoreSchema:
    definitions: list[core_schema.CoreSchema] = []
    if schema["type"] == "definitions":
        definitions = schema["definitions"]
        schema = schema["schema"]
        if schema["type"] == "definition-ref":
            ref = schema["schema_ref"]
            schema = next(item for item in definitions if item.get("ref") == ref)

    by_ref = {str(item["ref"]): item for item in definitions if "ref" in item}

    def replace(node: core_schema.CoreSchema) -> core_schema.CoreSchema:
        if node["type"] == "model-fields":
            fields = {}
            for name, field in node["fields"].items():
                inner = field["schema"]
                if inner["type"] == "default":
                    rewritten = {
                        **inner,
                        "schema": _nested_input_schema(inner["schema"], by_ref),
                    }
                    if "default_factory" in inner:
                        rewritten["default_factory"] = _request_default(
                            inner["default_factory"], id(inner)
                        )
                    inner = rewritten
                else:
                    inner = _nested_input_schema(inner, by_ref)
                if name in names:
                    inner = _path_merge_field(name, inner)
                fields[name] = {**field, "schema": inner}
            rewritten_fields = {**node, "fields": fields}
            if not names:
                return core_schema.no_info_before_validator_function(
                    _record_normalized_input, rewritten_fields
                )
            return rewritten_fields
        if node["type"] in {
            "model",
            "function-before",
            "function-after",
            "function-wrap",
        }:
            inner = replace(node["schema"])
            if definitions and node["type"] == "model":
                inner = core_schema.definitions_schema(inner, definitions)
            result = {**node, "schema": inner}
            if definitions:
                result.pop("ref", None)
                if node["type"] == "model" and not _CAN_DISABLE_PREBUILT:
                    # Compile only the root separately. Embedded models keep
                    # their native schema and smart-union scoring.
                    validator = SchemaValidator(cast(core_schema.CoreSchema, result))

                    def validate(value: Any) -> Any:
                        return validator.validate_python(
                            value, self_instance=_PATH_VALIDATION.get().initializing
                        )

                    return core_schema.no_info_plain_validator_function(validate)
            return cast(core_schema.CoreSchema, result)
        return node

    return replace(schema)


@lru_cache(maxsize=128)
def _path_merge_validator(
    model: type[BaseModel], names: frozenset[str]
) -> SchemaValidator:
    schema = _path_merge_schema(model.__pydantic_core_schema__, names)
    if _CAN_DISABLE_PREBUILT:
        return SchemaValidator(schema, _use_prebuilt=False)
    return SchemaValidator(schema)


def _at_input_path(values: Any, path: Sequence[str | int]) -> Any:
    try:
        for key in path:
            if isinstance(values, dict):
                values = values[key]
            elif isinstance(key, int) and isinstance(values, (list, tuple)):
                values = values[key]
            else:
                return _MISSING_PATH_INPUT
    except (KeyError, IndexError):
        return _MISSING_PATH_INPUT
    return values


def _aliases_overlap(
    values: dict[str, Any], left: list[str | int], right: list[str | int]
) -> bool:
    """Check for equal paths or a prefix, resolving negative list indices."""
    for index, (a, b) in enumerate(zip(left, right)):
        if a == b:
            continue
        if not isinstance(a, int) or not isinstance(b, int):
            return False
        parent = _at_input_path(values, left[:index])
        if not isinstance(parent, (list, tuple)):
            return False
        size = len(parent)
        if not (-size <= a < size and -size <= b < size and a % size == b % size):
            return False
    return True


def _visible_path_values(
    model: type[BaseModel],
    captured: _PathInput,
    path: dict[str, Any],
) -> None:
    """Expose unambiguous URL values to model-level input validators."""
    values = captured.values
    aliases: dict[str, list[list[str | int]]] = {}
    for name, field_info in model.model_fields.items():
        alias = field_info.validation_alias
        if alias is None or model.model_config.get("validate_by_alias") is False:
            aliases[name] = [[name]]
            continue
        if isinstance(alias, AliasChoices):
            choices = alias.convert_to_aliases()
        elif isinstance(alias, AliasPath):
            choices = [alias.path]
        else:
            choices = [[alias]]
        if model.model_config.get(
            "validate_by_name", model.model_config.get("populate_by_name", False)
        ):
            choices.append([name])
        aliases[name] = choices

    for name, value in path.items():
        choices = aliases[name]
        selected = next(
            (
                choice
                for choice in choices
                if _at_input_path(values, choice) is not _MISSING_PATH_INPUT
            ),
            next((choice for choice in choices if len(choice) == 1), choices[0]),
        )
        if any(
            other != name
            and any(
                _aliases_overlap(values, selected, choice) for choice in other_choices
            )
            for other, other_choices in aliases.items()
        ):
            continue
        same_input = _at_input_path(values, selected) == value
        parent = _at_input_path(values, selected[:-1])
        key = selected[-1]
        if isinstance(parent, dict):
            parent[key] = value
        elif (
            isinstance(parent, list)
            and isinstance(key, int)
            and -len(parent) <= key < len(parent)
        ):
            parent[key] = value
        else:
            continue
        original = next(
            (
                item
                for choice in choices
                if (item := _at_input_path(captured.normalized, choice))
                is not _MISSING_PATH_INPUT
            ),
            _MISSING_PATH_INPUT,
        )
        # A repeated URL input naturally produces the same normalized value.
        # A consumed body key may still have supplied a competing value.
        if same_input and values.keys() <= captured.normalized.keys():
            original = _MISSING_PATH_INPUT
        captured.body_inputs[name] = _validation_key(original)


def _validate_path_input(
    model: type[BaseModel],
    values: dict[str, Any],
    path: dict[str, Any],
    captured: _PathInput,
    *,
    record_defaults: bool = False,
) -> BaseModel:
    validator = _path_merge_validator(model, frozenset(path))
    instance = model.__new__(model) if model.__pydantic_custom_init__ else None
    token = _PATH_VALIDATION.set(
        _PathValidation(path, captured, record_defaults, instance)
    )
    try:
        if instance is None:
            return cast(BaseModel, validator.validate_python(values))
        object.__setattr__(instance, "__pydantic_validator__", validator)
        model.__init__(instance, **values)
        return instance
    finally:
        _PATH_VALIDATION.reset(token)


def _parse_path_params(path: str) -> list[str]:
    """Extract path param names from template, e.g. '/users/{id}' -> ['id']."""
    return re.findall(r"\{(\w+)\}", path)


def _collection_path(path_template: str) -> str:
    """Strip the last /{param} segment for store key. '/users/{id}' -> '/users'."""
    return re.sub(r"/\{\w+\}$", "", path_template)


def _normalize_bearer_tokens(tokens: Sequence[str] | None) -> tuple[str, ...] | None:
    """Coerce an allow-list to str tokens. Empty or None means the route is open."""
    if not tokens:
        return None
    normalized: list[str] = []
    for token in tokens:
        if isinstance(token, bytes):
            normalized.append(token.decode("utf-8"))
        else:
            normalized.append(str(token))
    return tuple(normalized)


def _validation_error_detail(exc: ValidationError) -> list[dict[str, Any]]:
    """Return JSON-safe Pydantic details, preserving exception context as text."""
    return cast(
        list[dict[str, Any]],
        jsonable_encoder(exc.errors(), custom_encoder={Exception: str}),
    )


class _UnprocessableEntityResponse(BaseModel):
    """List generation and request-validation error response shapes."""

    detail: str | list[dict[str, Any]]


class _ConfiguredUnprocessableEntityResponse(BaseModel):
    """A 422 whose detail can also come from a configured error or scenario."""

    detail: Any


class _Omitted(Enum):
    option = "omitted"


_OMITTED = _Omitted.option
_Declaration = TypeVar("_Declaration", bound=Callable[..., Any])


@dataclass(frozen=True)
class _ItemLookup:
    field: str
    reader: "EndpointSpec | None" = None


class EndpointSpec:
    """Stored spec for a single endpoint."""

    __slots__ = (
        "path",
        "methods",
        "input_model",
        "output_annotation",
        "handler",
        "list_count",
        "seed_from",
        "error_rate",
        "error_codes",
        "latency_ms",
        "jitter_ms",
        "filter_by",
        "rate_limit",
        "summary",
        "description",
        "tags",
        "bearer_tokens",
        "oauth",
        "errors",
        "scenario",
        "page_table",
        "status_code",
        "response_model",
        "_binding",
        "_legacy_models",
    )

    def __init__(
        self,
        path: str,
        methods: list[str],
        input_model: type[BaseModel],
        output_annotation: type | None,
        handler: Callable[..., Any],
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
        *,
        status_code: int | None = None,
        binding: RouteBinding | None = None,
        legacy_models: bool = True,
    ):
        self.path = path
        self.methods = methods
        self.input_model = input_model
        self.output_annotation = output_annotation
        self.status_code = (
            status_code
            if status_code is not None
            else (204 if output_annotation is None and methods == ["DELETE"] else 200)
        )
        self.response_model: Any = (
            output_annotation if self.status_code != 204 else None
        )
        self._binding = binding
        self._legacy_models = legacy_models
        self.handler = handler
        self.list_count = list_count
        self.seed_from = seed_from
        self.error_rate = error_rate
        self.error_codes = error_codes or [404, 500]
        self.latency_ms = latency_ms
        self.jitter_ms = jitter_ms
        self.filter_by = filter_by
        self.rate_limit = rate_limit
        self.summary = summary
        self.description = description
        self.tags = tags
        self.bearer_tokens = _normalize_bearer_tokens(bearer_tokens)
        self.oauth = oauth
        self.errors = None if errors is None else tuple(errors)
        self.scenario = None if scenario is None else tuple(scenario)
        self.page_table = page_table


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
            list_count,
            seed_from,
            error_rate,
            error_codes,
            latency_ms,
            jitter_ms,
            filter_by,
            rate_limit,
            summary,
            description,
            tags,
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
            list_count,
            seed_from,
            error_rate,
            error_codes,
            latency_ms,
            jitter_ms,
            filter_by,
            rate_limit,
            summary,
            description,
            tags,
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
            list_count,
            seed_from,
            error_rate,
            error_codes,
            latency_ms,
            jitter_ms,
            filter_by,
            rate_limit,
            summary,
            description,
            tags,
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
            list_count,
            seed_from,
            error_rate,
            error_codes,
            latency_ms,
            jitter_ms,
            filter_by,
            rate_limit,
            summary,
            description,
            tags,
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
        response_model: type | None | _Omitted = _OMITTED,
        status_code: int | None = None,
        dependencies: Sequence[params.Depends] = (),
    ) -> Callable[[_Declaration], _Declaration]:
        def decorator(func: _Declaration) -> _Declaration:
            try:
                explicit = None if input_model is _OMITTED else model_type(input_model)
                if input_model is not _OMITTED and explicit is None:
                    raise TypeError("input= requires a Pydantic model")
                binding = resolve_binding(
                    method,
                    path,
                    func,
                    explicit,
                    dependencies,
                    wrap_explicit=lambda model: _path_input_type(model, path),
                )
                operation = f"{method} {path}"
                selection = _policy_selection(binding.graph, operation)
                if selection is not None:
                    selection.validate(self._security_profile, operation)
                guard_schemas, _ = _guard_requirements(binding.graph)
                if self._security_profile is not None:
                    for name, schema in guard_schemas.items():
                        scheme = self._security_profile.schemes.get(name)
                        if scheme is not None and scheme.schema() != schema:
                            raise TypeError(
                                f"conflicting OpenAPI security scheme {name!r}"
                            )
                standalone_oauth = any(
                    isinstance(node.call, OAuthGuard)
                    for node in dependency_graph(binding.graph)
                )
                if (selection is not None and (oauth is not None or bearer_tokens)) or (
                    standalone_oauth
                    and (
                        oauth is not None
                        or bearer_tokens
                        or self._security_profile is not None
                        and self._security_profile.policy_for(operation) is not None
                    )
                ):
                    raise TypeError("competing route credential declarations")
                annotation, status, legacy = self._resolve_response(
                    method,
                    path,
                    func,
                    explicit is not None,
                    output,
                    response_model,
                    status_code,
                )
            except (AssertionError, TypeError, ValueError) as exc:
                raise TypeError(f"{method} {path}: {exc}") from exc
            spec = EndpointSpec(
                path=path,
                methods=[method],
                input_model=binding.input_model,
                output_annotation=annotation,
                handler=func,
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
                errors=errors,
                scenario=scenario,
                page_table=page_table,
                status_code=status,
                binding=binding,
                legacy_models=legacy,
            )
            spec.response_model = self._response_schema(spec)
            self._specs.append(spec)
            return func

        return decorator

    def _resolve_response(
        self,
        method: str,
        path: str,
        func: Callable[..., Any],
        explicit_input: bool,
        output: type | None | _Omitted,
        response_model: type | None | _Omitted,
        status: int | None,
    ) -> tuple[type | None, int, bool]:
        if output is not _OMITTED and response_model is not _OMITTED:
            raise TypeError("choose output= or response_model=")
        if response_model is None:
            raise TypeError("use status_code=204 and -> None for an empty response")
        if status is not None and (
            not isinstance(status, int) or not 200 <= status <= 299 or status == 205
        ):
            raise TypeError(
                "status_code= requires a supported 2xx status; use 204 for an empty response"
            )
        legacy_delete = (
            method == "DELETE" and explicit_input and response_model is _OMITTED
        )
        legacy = (
            explicit_input
            and response_model is _OMITTED
            and status is None
            and (output is not _OMITTED or legacy_delete)
        )
        inferred = (
            response_model is _OMITTED and output is _OMITTED and not legacy_delete
        )
        output_type: Any
        if inferred:
            returned = Signature.empty
            try:
                returned = annotation_in(
                    func,
                    getattr(func, "__annotations__", {}).get("return", Signature.empty),
                )
            except (NameError, TypeError, AttributeError, SyntaxError) as exc:
                raise TypeError(f"cannot resolve the return annotation: {exc}") from exc
            output_type = None if returned is type(None) else returned
        elif response_model is not _OMITTED:
            output_type = response_model
        else:
            output_type = None if output is _OMITTED else output
        if output_type is None and not (legacy_delete or (inferred and status == 204)):
            raise TypeError("use status_code=204 and -> None for an empty response")
        if output_type is not None and not (
            model_type(output_type) is output_type
            or (
                get_origin(output_type) is list
                and len(get_args(output_type)) == 1
                and isinstance(get_args(output_type)[0], type)
                and model_type(get_args(output_type)[0]) is get_args(output_type)[0]
            )
        ):
            raise TypeError(
                "declare a Pydantic response model, list[Model], or -> None with status_code=204"
            )
        params_in_path = (
            list(compile_path(path)[2])
            if not explicit_input or not legacy
            else _parse_path_params(path)
        )
        deleting_item = (
            self._store is not None and method == "DELETE" and bool(params_in_path)
        )
        if deleting_item and output_type is not None and not legacy:
            raise TypeError("stateful item DELETE requires status_code=204 and -> None")
        empty = output_type is None or deleting_item
        if status is not None and (status == 204) != empty:
            raise TypeError(
                "status_code=204 requires an empty response, and empty responses require 204"
            )
        if (
            self._store is not None
            and method in {"POST", "PUT", "PATCH"}
            and not legacy
        ):
            if model_type(output_type) is None or issubclass(
                output_type, (PaginatedResponse, PageSlice)
            ):
                raise TypeError(
                    "stateful writes require a single record response model"
                )
            if method != "POST" or params_in_path:
                item = self._stateful_item_path(path)
                if item is None:
                    raise TypeError(
                        "stateful writes require one trailing path ID parameter"
                    )
                if item[1] not in output_type.model_fields:
                    raise TypeError(
                        f"the stateful response model must declare the Python field {item[1]!r}"
                    )
        if deleting_item and not legacy and self._stateful_item_path(path) is None:
            raise TypeError("stateful deletion requires one trailing path ID parameter")
        return (
            output_type,
            status if status is not None else 204 if empty else 200,
            legacy,
        )

    def add_middleware(self, middleware_class: type[Any], **kwargs: Any) -> None:
        """Register a FastAPI/Starlette middleware. First added is outermost."""
        self._middleware.append((middleware_class, kwargs))

    def mount_into(self, app: FastAPI, path_prefix: str = "/") -> FastAPI:
        """Mount and return the child FastAPI app that serves these routes."""
        sub_app = self.as_fastapi()
        prefix = path_prefix.rstrip("/") or "/"
        app.mount(prefix, sub_app)
        return sub_app

    @staticmethod
    def _stateful_item_path(path: str) -> tuple[str, str] | None:
        _, path_format, convertors = compile_path(path)
        if len(convertors) == 1:
            field = next(iter(convertors))
            segment = f"/{{{field}}}"
            if path_format.endswith(segment):
                return path_format.removesuffix(segment) or "/", field
        return None

    def _collection_identities(self) -> dict[str, _ItemLookup]:
        if self._store is None:
            return {}
        items: dict[str, list[tuple[str, EndpointSpec]]] = {}
        for spec in self._specs:
            item = self._stateful_item_path(spec.path)
            if item is not None:
                collection, field = item
                items.setdefault(collection, []).append((field, spec))
        result = {}
        for spec in self._specs:
            if (
                spec.methods != ["POST"]
                or spec._legacy_models
                or spec.path not in items
            ):
                continue
            matching = items[spec.path]
            fields = {field for field, _ in matching}
            routes = tuple(f"{item.methods[0]} {item.path}" for _, item in matching)
            if len(fields) != 1:
                raise ValueError(
                    f"POST {spec.path}: conflicting item ID fields on {', '.join(routes)}"
                )
            field = fields.pop()
            model = model_type(spec.output_annotation)
            if model is None or field not in model.model_fields:
                raise ValueError(
                    f"POST {spec.path}: the response model must declare {field!r} for {', '.join(routes)}"
                )
            reader = next(
                (item for _, item in matching if item.methods == ["GET"]), None
            )
            result[spec.path] = _ItemLookup(field, reader)
        return result

    def _collection_identity_errors(self) -> list[str]:
        try:
            self._collection_identities()
        except ValueError as exc:
            return [str(exc)]
        return []

    def as_fastapi(self) -> FastAPI:
        """Build and return a FastAPI application with all registered endpoints."""
        if self._validate_links:
            link_errors = validate_specs(self._specs)
            if link_errors:
                raise ValueError("Link validation failed:\n" + "\n".join(link_errors))
        collection_ids = self._collection_identities()
        app = FastAPI()
        for mw_class, mw_kwargs in reversed(self._middleware):
            app.add_middleware(cast(Any, mw_class), **mw_kwargs)
        if self._security_profile is not None:
            self._install_security(app, self._security_profile)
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
                key = (spec.path, method)
                if key in seen:
                    raise ValueError(
                        f"Duplicate {method} endpoint registered for path {spec.path!r}. "
                        "Register only one handler per (path, method)."
                    )
                seen.add(key)
                self._register_handler(app, spec, collection_ids.get(spec.path))

        bindings = {
            (spec.methods[0], compile_path(spec.path)[1]): spec._binding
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
            f"{spec.methods[0]} {compile_path(spec.path)[1]}"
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
                (method, compile_path(spec.path)[1]): spec.path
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

    @staticmethod
    def _security(request: Request) -> tuple[SecurityRuntime, SecurityContext] | None:
        runtime = getattr(request.app.state, "security", None)
        context = getattr(request.state, "security_context", None)
        if isinstance(runtime, SecurityRuntime) and isinstance(
            context, SecurityContext
        ):
            return runtime, context
        return None

    def _authorize_resource(self, request: Request, resource: BaseModel) -> None:
        security = self._security(request)
        if security is not None:
            runtime, context = security
            runtime.authorize(context, resource=resource)

    def _raise_stateful_not_found(
        self, request: Request, collection_path: str, id_field: str, id_value: object
    ) -> NoReturn:
        security = self._security(request)
        if security is not None:
            runtime, context = security
            if context.policy is not None and context.policy.conceal:
                runtime.reject(context, 404, "resource_not_found")

        detail: str | dict[str, str] = "Not found"
        if self._verbose_errors:
            detail = {
                "detail": "Not found",
                "collection": collection_path,
                "id_field": id_field,
                "id_value": str(id_value),
            }
        raise HTTPException(status_code=404, detail=detail)

    def _write_fields(
        self,
        request: Request,
        fields: set[str],
        *,
        current: BaseModel | None = None,
        replacement: BaseModel | None = None,
    ) -> None:
        security = self._security(request)
        if security is not None:
            runtime, context = security
            if (
                current is not None
                and replacement is not None
                and context.policy is not None
            ):
                fields = fields | {
                    name
                    for name in context.policy.write_roles
                    if getattr(current, name, None) != getattr(replacement, name, None)
                }
            runtime.authorize(context, fields=fields)

    def _route_response(
        self,
        spec: EndpointSpec,
        request: Request,
        value: BaseModel | list[BaseModel],
        *,
        serialize: bool = False,
        lookup: _ItemLookup | None = None,
    ) -> BaseModel | list[BaseModel] | JSONResponse:
        annotation = spec.output_annotation
        assert annotation is not None
        security = self._security(request)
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

    def _response_schema(self, spec: EndpointSpec) -> Any:
        annotation = spec.output_annotation
        if spec.status_code == 204:
            return None
        if annotation is None or self._security_profile is None:
            return annotation
        policy = self._security_profile.policy_for(f"{spec.methods[0]} {spec.path}")
        if policy is None or not policy.response_projections:
            return annotation
        shapes: list[Any] = []
        for projection in policy.response_projections:
            model = projection.model
            if get_origin(annotation) is list:
                shapes.append(list[model])
            elif is_page_slice_output(annotation):
                shapes.append(cast(Any, PageSlice)[model])
            elif isinstance(annotation, type) and issubclass(
                annotation, PaginatedResponse
            ):
                shapes.append(cast(Any, PaginatedResponse)[model])
            else:
                shapes.append(model)
        return reduce(or_, shapes)

    def _resolve_seed(
        self, seed_from: str | None, input_instance: BaseModel
    ) -> int | None:
        """Resolve seed from API default or input field."""
        if self._seed is not None:
            return self._seed
        if seed_from:
            val = input_instance.model_dump().get(seed_from)
            if val is not None:
                try:
                    return int(val)
                except (TypeError, ValueError, OverflowError):
                    pass
        return None

    async def _await_latency(self, latency_ms: float, jitter_ms: float) -> None:
        """Await latency simulation. Call from async handler."""
        if latency_ms <= 0 and jitter_ms <= 0:
            return
        base_s = latency_ms / 1000
        jitter_s = random.uniform(-jitter_ms, jitter_ms) / 1000
        duration = max(0, base_s + jitter_s)
        if duration > 0:
            await asyncio.sleep(duration)

    def _maybe_raise_error(
        self, error_rate: float, error_codes: list[int], seed: int | None
    ) -> None:
        """With probability error_rate, raise HTTPException."""
        if error_rate <= 0:
            return
        rng = random.Random(seed) if seed is not None else random
        if rng.random() < error_rate:
            code = rng.choice(error_codes)
            raise HTTPException(status_code=code, detail="Simulated error")

    def _resolve_list_count(
        self, list_count: int | str | None, input_instance: BaseModel
    ) -> int:
        """Resolve list_count to int; when str, use input field value."""
        if isinstance(list_count, int):
            return max(1, list_count)
        if list_count is None:
            return max(1, self._default_list_count)
        val = input_instance.model_dump().get(list_count, 5)
        try:
            n = int(val) if val is not None else 5
            return max(1, n)
        except (TypeError, ValueError, OverflowError):
            return 5

    def _merge_path_params(
        self,
        input_model: type[BaseModel],
        data: BaseModel | None,
        path_params: dict[str, Any],
    ) -> BaseModel:
        """Merge path params into validated input for build_response."""
        allowed = {
            key: value
            for key, value in path_params.items()
            if key in input_model.model_fields
        }
        if data is not None and not allowed:
            return data

        captured = (
            vars(data).pop("_semblance_path_input", None) if data is not None else None
        )
        if captured is None:
            captured = _PathInput(dict(data) if data is not None else {})
        values = captured.values
        try:
            if allowed:
                _visible_path_values(input_model, captured, allowed)
                merged = _validate_path_input(input_model, values, allowed, captured)
            else:
                merged = input_model.model_validate(values)
        except ValidationError as exc:
            raise HTTPException(
                status_code=422, detail=_validation_error_detail(exc)
            ) from exc
        if data is not None:
            merged.model_fields_set.intersection_update(
                data.model_fields_set | allowed.keys()
            )
        merged.model_fields_set.update(allowed)
        return merged

    def _check_rate_limit(self, spec: EndpointSpec) -> None:
        """Raise HTTPException 429 if rate limit exceeded."""
        if spec.rate_limit is None or spec.rate_limit <= 0:
            return
        method = spec.methods[0]
        if not self._rate_limiter.check_and_record(spec.path, method, spec.rate_limit):
            raise HTTPException(
                status_code=429, detail="Rate limit exceeded (simulated)"
            )

    def _check_bearer(self, spec: EndpointSpec, request: Request) -> None:
        """Check the static allow-list and any OAuth engine enabled for the route."""
        allowed = spec.bearer_tokens
        oauth = spec.oauth
        if allowed is None and oauth is None:
            return
        challenge = {"WWW-Authenticate": "Bearer"} if oauth is not None else None
        try:
            presented = read_bearer_token(request.headers.getlist("authorization"))
        except ValueError:
            presented = None
        if presented is None:
            raise HTTPException(
                status_code=401, detail="Unauthorized", headers=challenge
            )
        matched = False
        for token in allowed or ():
            if len(presented) != len(token):
                continue
            try:
                if hmac.compare_digest(presented, token):
                    matched = True
            except TypeError:
                continue
        if not matched and (oauth is None or not oauth.accepts(presented)):
            raise HTTPException(
                status_code=401, detail="Unauthorized", headers=challenge
            )

    def _apply_error_map(self, spec: EndpointSpec, merged: BaseModel) -> None:
        if not spec.errors:
            return
        for case in spec.errors:
            if case.when(merged):
                raise HTTPException(status_code=case.status, detail=case.detail)

    def _apply_scenario(self, spec: EndpointSpec) -> None:
        if not spec.scenario:
            return
        key = (spec.methods[0], spec.path)
        idx = self._scenario_index.get(key, 0)
        step = spec.scenario[min(idx, len(spec.scenario) - 1)]
        self._scenario_index[key] = idx + 1
        if step.status != 200:
            detail = step.detail if step.detail is not None else "Simulated error"
            raise HTTPException(status_code=step.status, detail=detail)

    async def _after_validated_input(
        self,
        spec: EndpointSpec,
        merged: BaseModel,
        *,
        simulate_random_errors: bool = True,
    ) -> int | None:
        seed = self._resolve_seed(spec.seed_from, merged)
        self._apply_error_map(spec, merged)
        self._apply_scenario(spec)
        if simulate_random_errors:
            self._maybe_raise_error(spec.error_rate, spec.error_codes, seed)
        await self._await_latency(spec.latency_ms, spec.jitter_ms)
        return seed

    async def _run_preamble(
        self,
        spec: EndpointSpec,
        request: Request,
        values: dict[str, Any],
    ) -> tuple[BaseModel, int | None, set[str]]:
        self._check_rate_limit(spec)
        self._check_bearer(spec, request)
        binding = spec._binding
        assert binding is not None
        data, supplied = binding.bind(values)
        if request.method in {"POST", "PUT", "PATCH", "DELETE"}:
            supplied.update(
                getattr(request.state, "_semblance_dependency_body_fields", ())
            )
            self._write_fields(request, supplied)
        try:
            if binding.inferred:
                assert data is not None
                merged = data
            else:
                merged = self._merge_path_params(
                    spec.input_model, data, dict(request.path_params)
                )
        except (HTTPException, ValidationError) as exc:
            if self._security(request) is not None:
                raise HTTPException(422, "Invalid request input") from None
            if isinstance(exc, ValidationError):
                raise HTTPException(422, _validation_error_detail(exc)) from None
            raise
        seed = await self._after_validated_input(spec, merged)
        return merged, seed, supplied

    def _page_table_response(
        self,
        spec: EndpointSpec,
        request: Request,
        merged: BaseModel,
        output_annotation: type,
    ) -> BaseModel | list[BaseModel]:
        table = spec.page_table
        assert table is not None
        raw = merged.model_dump().get(table.token_field)
        key: str | None = None if raw in (None, "") else str(raw)
        if key not in table.pages:
            raise HTTPException(status_code=400, detail="Invalid page token")
        is_list = get_origin(output_annotation) is list
        if is_list:
            model = get_output_model_for_type(output_annotation)
        else:
            if not is_page_slice_output(output_annotation):
                raise TypeError("page_table requires list[Model] or PageSlice[Model]")
            slice_model = cast(type[BaseModel], output_annotation)
            items_field = slice_model.model_fields.get("items")
            model = (
                get_output_model_for_type(items_field.annotation)
                if items_field is not None and items_field.annotation is not None
                else None
            )
        if model is None:
            raise TypeError("page_table requires list[Model] or PageSlice[Model]")

        security = self._security(request)
        filtered = security is not None and _requires_resource(security[1].policy)

        def items_for(token: str | None) -> list[BaseModel]:
            items = [
                model.model_validate(item) if isinstance(item, dict) else item
                for item in table.pages[token]
            ]
            if security is not None:
                runtime, context = security
                return [
                    item for item in items if runtime.visible(context, resource=item)
                ]
            return items

        items = items_for(key)
        next_token = table.next_tokens.get(key)
        if filtered:
            # Configured fixture pages preserve their tokens. Skip pages that have
            # fixture rows but no rows the caller is permitted to read.
            if key is not None and table.pages[key] and not items:
                raise HTTPException(status_code=400, detail="Invalid page token")
            seen = {key}
            while next_token is not None and next_token in table.pages:
                if next_token in seen:
                    next_token = None
                    break
                seen.add(next_token)
                candidates = items_for(next_token)
                if candidates or not table.pages[next_token]:
                    if not items and key is None and table.pages[key]:
                        items = candidates
                        next_token = table.next_tokens.get(next_token)
                    else:
                        break
                else:
                    next_token = table.next_tokens.get(next_token)
        if is_list:
            return items
        return cast(type[BaseModel], output_annotation).model_validate(
            {"items": items, "next_page_token": next_token}
        )

    def _generated_response(
        self,
        spec: EndpointSpec,
        request: Request,
        merged: BaseModel,
        seed: int | None,
        output_annotation: type,
        list_count: int | str | None,
        filter_by: str | None,
    ) -> BaseModel | list[BaseModel]:
        if spec.page_table is not None:
            return self._page_table_response(spec, request, merged, output_annotation)
        count = self._resolve_list_count(list_count, merged)
        security = self._security(request)
        visibility: Callable[[BaseModel], bool] | None = None
        if security is not None:
            runtime, context = security
            if _requires_resource(context.policy):

                def visible(item: BaseModel) -> bool:
                    return runtime.visible(context, resource=item)

                visibility = visible
        try:
            return build_response(
                output_annotation,
                spec.input_model,
                merged,
                list_count=count,
                seed=seed,
                filter_by=filter_by,
                request=request,
                max_generation_attempts=self._max_generation_attempts,
                item_visible=visibility,
            )
        except ListGenerationLimitError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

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
            for name in _parse_path_params(spec.path)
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

    def _item_identity(
        self, request: Request, spec: EndpointSpec, merged: BaseModel
    ) -> tuple[str, str, object] | None:
        binding = spec._binding
        assert binding is not None
        if binding.inferred or not spec._legacy_models:
            item = self._stateful_item_path(spec.path)
        else:
            names = _parse_path_params(spec.path)
            item = (_collection_path(spec.path), names[0]) if names else None
            if item is None and spec.methods[0] == "GET":
                item = self._stateful_item_path(spec.path)
        if item is None:
            return None
        collection, field = item
        value = (
            getattr(merged, field)
            if binding.inferred
            else request.path_params.get(field)
        )
        return (collection, field, value) if value is not None else None

    def _get_stored_list(
        self, spec: EndpointSpec, request: Request, merged: BaseModel
    ) -> BaseModel | list[BaseModel] | JSONResponse:
        assert self._store is not None
        items = self._store.get_all(spec.path)
        if spec.filter_by:
            target = merged.model_dump().get(spec.filter_by)
            items = [
                item for item in items if getattr(item, spec.filter_by, None) == target
            ]
        security = self._security(request)
        if security is not None:
            runtime, context = security
            items = [item for item in items if runtime.visible(context, resource=item)]
        return self._route_response(spec, request, items)

    def _generate(
        self, spec: EndpointSpec, request: Request, merged: BaseModel, seed: int | None
    ) -> BaseModel | list[BaseModel]:
        annotation = spec.output_annotation
        assert annotation is not None
        return self._generated_response(
            spec, request, merged, seed, annotation, spec.list_count, spec.filter_by
        )

    def _read_item(
        self, request: Request, item: tuple[str, str, object], *, required: bool
    ) -> BaseModel | None:
        assert self._store is not None
        collection, field, value = item
        record = self._store.get_by_id(collection, value, field)
        if record is not None:
            self._authorize_resource(request, record)
        elif required:
            self._raise_stateful_not_found(request, collection, field, value)
        return record

    def _verify_collection_id(
        self,
        value: object,
        lookup: _ItemLookup,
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
                item_path = self._stateful_item_path(reader.path)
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
        lookup: _ItemLookup,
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
        item: tuple[str, str, object] | None,
        lookup: _ItemLookup | None,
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
            record = self._generate(spec, request, merged, seed)
            if isinstance(record, list) or (item is None and method != "POST"):
                if item is not None and method != "POST":
                    raise TypeError(f"{method} response must be a single model")
                if isinstance(record, BaseModel):
                    self._authorize_resource(request, record)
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
            self._authorize_resource(request, record)
            if current is not None and method in {"PUT", "PATCH"}:
                self._write_fields(
                    request, supplied, current=current, replacement=record
                )
            response = self._route_response(
                spec, request, record, serialize=True, lookup=lookup
            )
            if current is None:
                store.append(collection, record)
            else:
                store.update(collection, value, record, field)
            return response

    def _register_handler(
        self, app: FastAPI, spec: EndpointSpec, lookup: _ItemLookup | None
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
            merged, seed, supplied = await self._run_preamble(spec, request, values)
            if serves_stored_list:
                return self._get_stored_list(spec, request, merged)
            item = (
                self._item_identity(request, spec, merged)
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
                security = self._security(request)
                if security is not None and _requires_resource(security[1].policy):
                    self._authorize_resource(request, merged)
                return Response(status_code=204)
            if store is not None and method in {"POST", "PUT", "PATCH"}:
                return self._write_record(
                    spec, request, merged, seed, supplied, item, lookup
                )
            generated = self._generate(spec, request, merged, seed)
            if isinstance(generated, BaseModel) and (
                method != "GET"
                or not isinstance(generated, (PaginatedResponse, PageSlice))
            ):
                self._authorize_resource(request, generated)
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
            and (lookup is not None or self._stateful_item_path(spec.path) is not None)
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
