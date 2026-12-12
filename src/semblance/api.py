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
from functools import lru_cache, reduce
from inspect import signature
from operator import or_
from typing import Annotated, Any, NoReturn, Self, cast, get_origin
from uuid import uuid4

from fastapi import Body, FastAPI, HTTPException, Query, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from fastapi.routing import APIRoute
from pydantic import (
    AliasChoices,
    AliasPath,
    BaseModel,
    ValidationError,
    ValidatorFunctionWrapHandler,
    WrapValidator,
)
from pydantic_core import SchemaValidator, core_schema
from starlette.routing import compile_path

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
    SecurityPolicy,
    SecurityProfile,
    SecurityRuntime,
)
from semblance.security_controls import ControlDenied
from semblance.state import StatefulStore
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


def _has_row_policy(policy: SecurityPolicy | None) -> bool:
    return policy is not None and any(
        field is not None
        for field in (
            policy.owner_field,
            policy.tenant_field,
            policy.grant_field,
            policy.resource_check,
        )
    )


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
    ):
        self.path = path
        self.methods = methods
        self.input_model = input_model
        self.output_annotation = output_annotation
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
        input: type[BaseModel],
        output: type,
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
    ) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
        """
        Register a GET endpoint. Query parameters are validated against `input`.
        Response is generated from `output` (single model or list[model]).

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
            errors=errors,
            scenario=scenario,
            page_table=page_table,
        )

    def post(
        self,
        path: str,
        *,
        input: type[BaseModel],
        output: type,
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
    ) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
        """
        Register a POST endpoint. Request body is validated against `input`.
        Response is generated from `output` (single model or list[model]).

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
            errors=errors,
            scenario=scenario,
            page_table=page_table,
        )

    def put(
        self,
        path: str,
        *,
        input: type[BaseModel],
        output: type,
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
    ) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
        """
        Register a PUT endpoint. Request body is validated against `input`.
        Response is generated from `output` (single model or list[model]).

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
            errors=errors,
            scenario=scenario,
            page_table=page_table,
        )

    def patch(
        self,
        path: str,
        *,
        input: type[BaseModel],
        output: type,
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
    ) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
        """
        Register a PATCH endpoint. Request body is validated against `input`.
        Response is generated from `output` (single model or list[model]).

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
            errors=errors,
            scenario=scenario,
            page_table=page_table,
        )

    def delete(
        self,
        path: str,
        *,
        input: type[BaseModel],
        output: type | None = None,
        rate_limit: float | None = None,
        summary: str | None = None,
        description: str | None = None,
        tags: list[str] | None = None,
        bearer_tokens: Sequence[str] | None = None,
        errors: Sequence[ErrorCase] | None = None,
        scenario: Sequence[ScenarioStep] | None = None,
        page_table: PageTable | None = None,
        oauth: OAuthEngine | None = None,
    ) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
        """
        Register a DELETE endpoint. Path params (and optional body) are validated
        against `input`. If `output` is None, returns 204 No Content.
        If `output` is a model, returns 200 with generated body.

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
            errors=errors,
            scenario=scenario,
            page_table=page_table,
        )

    def _register(
        self,
        path: str,
        method: str,
        input_model: type[BaseModel],
        output: type | None,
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
    ) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
        def decorator(func: Callable[..., Any]) -> Callable[..., Any]:
            self._specs.append(
                EndpointSpec(
                    path=path,
                    methods=[method],
                    input_model=input_model,
                    output_annotation=output,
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
                )
            )
            return func

        return decorator

    def add_middleware(self, middleware_class: type[Any], **kwargs: Any) -> None:
        """Register a FastAPI/Starlette middleware. First added is outermost."""
        self._middleware.append((middleware_class, kwargs))

    def mount_into(self, app: FastAPI, path_prefix: str = "/") -> None:
        """Mount this Semblance API at path_prefix on an existing FastAPI app."""
        sub_app = self.as_fastapi()
        prefix = path_prefix.rstrip("/") or "/"
        app.mount(prefix, sub_app)

    def as_fastapi(self) -> FastAPI:
        """Build and return a FastAPI application with all registered endpoints."""
        if self._validate_links:
            link_errors = validate_specs(self._specs)
            if link_errors:
                raise ValueError("Link validation failed:\n" + "\n".join(link_errors))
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
                if method == "GET":
                    self._register_get(app, spec)
                elif method == "POST":
                    self._register_post(app, spec)
                elif method == "PUT":
                    self._register_put(app, spec)
                elif method == "PATCH":
                    self._register_patch(app, spec)
                elif method == "DELETE":
                    self._register_delete(app, spec)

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

                async def secured(request: Request) -> Response:
                    request_id = uuid4().hex
                    await runtime.authenticate(
                        request, f"{request.method} {template}", request_id=request_id
                    )
                    response = await handler(request)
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
        self, request: Request, collection_path: str, id_field: str, id_value: str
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
                "id_value": id_value,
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
        self, spec: EndpointSpec, request: Request, value: BaseModel | list[BaseModel]
    ) -> BaseModel | list[BaseModel] | JSONResponse:
        annotation = spec.output_annotation
        assert annotation is not None
        security = self._security(request)
        if security is not None:
            runtime, context = security
            if (
                spec.page_table is None
                and isinstance(value, PageSlice)
                and _has_row_policy(context.policy)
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
                return JSONResponse(
                    jsonable_encoder(result),
                    headers={"Cache-Control": "private, no-store"},
                )
        if self._validate_responses:
            validate_response(annotation, value)
        return value

    def _response_schema(self, spec: EndpointSpec) -> Any:
        annotation = spec.output_annotation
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
        data: BaseModel,
        *,
        simulate_random_errors: bool = True,
    ) -> tuple[BaseModel, int | None]:
        self._check_rate_limit(spec)
        self._check_bearer(spec, request)
        if request.method in {"POST", "PUT", "PATCH"}:
            self._write_fields(request, data.model_fields_set)
        try:
            merged = self._merge_path_params(
                spec.input_model, data, dict(request.path_params)
            )
        except HTTPException:
            if self._security(request) is not None:
                raise HTTPException(422, "Invalid request input") from None
            raise
        seed = await self._after_validated_input(
            spec, merged, simulate_random_errors=simulate_random_errors
        )
        return merged, seed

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
        filtered = security is not None and _has_row_policy(security[1].policy)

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
            if _has_row_policy(context.policy):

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
        if path_params:
            extra_oa: dict[str, Any] = {"parameters": path_params}
            if spec.methods == ["DELETE"] and spec.output_annotation is None:
                extra_oa["responses"] = {"204": {"description": "No Content"}}
            kwargs["openapi_extra"] = extra_oa
        if spec.summary is not None:
            kwargs["summary"] = spec.summary
        if spec.description is not None:
            kwargs["description"] = spec.description
        if spec.tags is not None:
            kwargs["tags"] = spec.tags
        return kwargs

    def _register_get(self, app: FastAPI, spec: EndpointSpec) -> None:
        input_type = _path_input_type(spec.input_model, spec.path)
        output_annotation = spec.output_annotation
        list_count = spec.list_count
        filter_by = spec.filter_by
        store = self._store
        list_store = (
            store
            if spec.page_table is None and get_origin(output_annotation) is list
            else None
        )
        path = spec.path

        async def handler(
            request: Request,
            query: Annotated[input_type, Query()],
        ) -> Any:
            assert output_annotation is not None
            merged, seed = await self._run_preamble(spec, request, query)
            response: BaseModel | list[BaseModel]
            if list_store is not None:
                response = list_store.get_all(path)
                if filter_by:
                    target = merged.model_dump().get(filter_by)
                    response = [
                        item
                        for item in response
                        if getattr(item, filter_by, None) == target
                    ]
                security = self._security(request)
                if security is not None:
                    runtime, context = security
                    response = [
                        item
                        for item in response
                        if runtime.visible(context, resource=item)
                    ]
                return self._route_response(spec, request, response)
            if store is not None and get_origin(output_annotation) is not list:
                path_param_names = _parse_path_params(path)
                if path_param_names:
                    path_params = dict(request.path_params)
                    collection_path = _collection_path(path)
                    id_field = path_param_names[0]
                    id_value = path_params.get(id_field)
                    if id_value is not None:
                        item = store.get_by_id(collection_path, id_value, id_field)
                        if item is not None:
                            self._authorize_resource(request, item)
                            return self._route_response(spec, request, item)
                        self._raise_stateful_not_found(
                            request, collection_path, id_field, id_value
                        )
            response = self._generated_response(
                spec,
                request,
                merged,
                seed,
                output_annotation,
                list_count,
                filter_by,
            )
            if isinstance(response, BaseModel) and not isinstance(
                response, (PaginatedResponse, PageSlice)
            ):
                self._authorize_resource(request, response)
            return self._route_response(spec, request, response)

        kwargs: dict[str, Any] = {
            "response_model": self._response_schema(spec),
            **self._route_kwargs(spec, serves_stored_list=list_store is not None),
        }
        app.get(spec.path, **kwargs)(handler)

    def _register_post(self, app: FastAPI, spec: EndpointSpec) -> None:
        assert spec.output_annotation is not None
        input_type = _path_input_type(spec.input_model, spec.path)
        output_annotation = spec.output_annotation
        list_count = spec.list_count
        filter_by = spec.filter_by
        store = self._store
        path = spec.path

        async def handler(
            request: Request,
            body: input_type,
        ) -> Any:
            merged, seed = await self._run_preamble(spec, request, body)
            response: BaseModel | list[BaseModel] = self._generated_response(
                spec,
                request,
                merged,
                seed,
                output_annotation,
                list_count,
                filter_by,
            )
            if store is not None and not isinstance(response, list):
                store_path = path
                path_param_names = _parse_path_params(path)
                if path_param_names:
                    store_path = _collection_path(path)
                    id_field = path_param_names[0]
                    id_value = dict(request.path_params).get(id_field)
                    if id_value is not None and (
                        id_field in type(response).model_fields
                        or "id" in type(response).model_fields
                    ):
                        dumped = response.model_dump()
                        dumped[id_field] = id_value
                        response = type(response).model_validate(dumped)
                self._authorize_resource(request, response)
                response = store.add(store_path, response)
            elif isinstance(response, BaseModel):
                self._authorize_resource(request, response)
            return self._route_response(spec, request, response)

        kwargs: dict[str, Any] = {
            "response_model": self._response_schema(spec),
            **self._route_kwargs(spec),
        }
        app.post(spec.path, **kwargs)(handler)

    def _register_put(self, app: FastAPI, spec: EndpointSpec) -> None:
        assert spec.output_annotation is not None
        input_type = _path_input_type(spec.input_model, spec.path)
        output_annotation = spec.output_annotation
        list_count = spec.list_count
        filter_by = spec.filter_by
        store = self._store
        path = spec.path

        async def handler(
            request: Request,
            body: input_type,
        ) -> Any:
            merged, seed = await self._run_preamble(spec, request, body)
            checked_replacement = False
            response: BaseModel | list[BaseModel] = self._generated_response(
                spec,
                request,
                merged,
                seed,
                output_annotation,
                list_count,
                filter_by,
            )
            if store is not None:
                path_param_names = _parse_path_params(path)
                if path_param_names:
                    path_params = dict(request.path_params)
                    collection_path = _collection_path(path)
                    id_field = path_param_names[0]
                    id_value = path_params.get(id_field)
                    if id_value is not None:
                        if not isinstance(response, BaseModel):
                            raise TypeError("PUT response must be a single model")
                        resp: BaseModel = response
                        if (
                            "id" in type(resp).model_fields
                            or id_field in type(resp).model_fields
                        ):
                            data = resp.model_dump()
                            data[id_field] = id_value
                            resp = type(resp).model_validate(data)
                        existing = store.get_by_id(collection_path, id_value, id_field)
                        self._authorize_resource(request, resp)
                        checked_replacement = True
                        if existing is not None:
                            self._authorize_resource(request, existing)
                            self._write_fields(
                                request,
                                cast(BaseModel, body).model_fields_set,
                                current=existing,
                                replacement=resp,
                            )
                            resp = (
                                store.update(
                                    collection_path,
                                    id_value,
                                    resp,
                                    id_field,
                                )
                                or resp
                            )
                        else:
                            resp = store.add(collection_path, resp)
                        response = resp
            if isinstance(response, BaseModel) and not checked_replacement:
                self._authorize_resource(request, response)
            return self._route_response(spec, request, response)

        kwargs: dict[str, Any] = {
            "response_model": self._response_schema(spec),
            **self._route_kwargs(spec),
        }
        app.put(spec.path, **kwargs)(handler)

    def _register_patch(self, app: FastAPI, spec: EndpointSpec) -> None:
        assert spec.output_annotation is not None
        input_type = _path_input_type(spec.input_model, spec.path)
        output_annotation = spec.output_annotation
        list_count = spec.list_count
        filter_by = spec.filter_by
        store = self._store
        path = spec.path

        async def handler(
            request: Request,
            body: input_type,
        ) -> Any:
            merged, seed = await self._run_preamble(spec, request, body)
            checked_replacement = False
            existing: BaseModel | None = None
            if store is not None:
                path_param_names = _parse_path_params(path)
                if path_param_names:
                    path_params = dict(request.path_params)
                    collection_path = _collection_path(path)
                    id_field = path_param_names[0]
                    id_value = path_params.get(id_field)
                    if id_value is not None:
                        existing = store.get_by_id(collection_path, id_value, id_field)
                        if existing is None:
                            self._raise_stateful_not_found(
                                request, collection_path, id_field, id_value
                            )
                        self._authorize_resource(request, existing)
            response: BaseModel | list[BaseModel] = self._generated_response(
                spec,
                request,
                merged,
                seed,
                output_annotation,
                list_count,
                filter_by,
            )
            if store is not None:
                path_param_names = _parse_path_params(path)
                if path_param_names:
                    path_params = dict(request.path_params)
                    collection_path = _collection_path(path)
                    id_field = path_param_names[0]
                    id_value = path_params.get(id_field)
                    if id_value is not None:
                        if not isinstance(response, BaseModel):
                            raise TypeError("PATCH response must be a single model")
                        resp: BaseModel = response
                        if id_field in type(resp).model_fields:
                            data = resp.model_dump()
                            data[id_field] = id_value
                            resp = type(resp).model_validate(data)
                        self._authorize_resource(request, resp)
                        checked_replacement = True
                        if existing is not None:
                            self._write_fields(
                                request,
                                cast(BaseModel, body).model_fields_set,
                                current=existing,
                                replacement=resp,
                            )
                        updated = store.update(
                            collection_path,
                            id_value,
                            resp,
                            id_field,
                        )
                        if updated is not None:
                            response = updated
                        else:
                            response = resp
            if isinstance(response, BaseModel) and not checked_replacement:
                self._authorize_resource(request, response)
            return self._route_response(spec, request, response)

        kwargs: dict[str, Any] = {
            "response_model": self._response_schema(spec),
            **self._route_kwargs(spec),
        }
        app.patch(spec.path, **kwargs)(handler)

    def _register_delete(self, app: FastAPI, spec: EndpointSpec) -> None:
        input_model = spec.input_model
        input_type = _path_input_type(input_model, spec.path)
        output_annotation = spec.output_annotation
        store = self._store
        path = spec.path

        async def handler(
            request: Request,
            body: input_type | None = Body(None),
        ) -> Any:
            self._check_rate_limit(spec)
            self._check_bearer(spec, request)
            if body is not None:
                self._write_fields(request, body.model_fields_set)
            path_params = dict(request.path_params)
            try:
                merged = self._merge_path_params(input_model, body, path_params)
            except HTTPException:
                if self._security(request) is not None:
                    raise HTTPException(422, "Invalid request input") from None
                raise
            seed = await self._after_validated_input(spec, merged)
            if store is not None:
                path_param_names = _parse_path_params(path)
                if path_param_names:
                    id_field = path_param_names[0]
                    id_value = path_params.get(id_field)
                    if id_value is not None:
                        collection_path = _collection_path(path)
                        if self._security(request) is not None:
                            existing = store.get_by_id(
                                collection_path, id_value, id_field
                            )
                            if existing is not None:
                                self._authorize_resource(request, existing)
                        if not store.remove(collection_path, id_value, id_field):
                            self._raise_stateful_not_found(
                                request, collection_path, id_field, id_value
                            )
                        return Response(status_code=204)
            if output_annotation is None:
                return Response(status_code=204)
            response: BaseModel | list[BaseModel] = self._generated_response(
                spec,
                request,
                merged,
                seed,
                output_annotation,
                1,
                None,
            )
            if isinstance(response, BaseModel):
                self._authorize_resource(request, response)
            return self._route_response(spec, request, response)

        kwargs: dict[str, Any] = {**self._route_kwargs(spec)}
        if output_annotation is not None:
            kwargs["response_model"] = self._response_schema(spec)
        app.delete(spec.path, **kwargs)(handler)
