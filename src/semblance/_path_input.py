"""Revalidate explicit input models with authoritative URL fields."""

from collections import deque
from collections.abc import Callable, Sequence
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import dataclass, field, fields, is_dataclass
from functools import lru_cache
from inspect import signature
from typing import Annotated, Any, Self, cast

from pydantic import (
    AliasChoices,
    AliasPath,
    BaseModel,
    ValidatorFunctionWrapHandler,
    WrapValidator,
)
from pydantic_core import SchemaValidator, core_schema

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


def path_input_type(model: type[BaseModel], path_fields: set[str]) -> Any:
    if path_fields.isdisjoint(model.model_fields):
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


@lru_cache(maxsize=128)
def _standalone_path_validator(
    model: type[BaseModel], name: str
) -> SchemaValidator | None:
    schema = model.__pydantic_core_schema__
    definitions: list[core_schema.CoreSchema] = []
    if schema["type"] == "definitions":
        definitions = schema["definitions"]
        schema = schema["schema"]
    by_ref = {definition["ref"]: definition for definition in definitions}

    # Find the field beneath model validators. Those validators, plus any
    # field validators that can read sibling data, belong to the actual GET.
    config: core_schema.CoreConfig | None = None
    while schema["type"] != "model-fields":
        if schema["type"] == "definition-ref":
            schema = by_ref[schema["schema_ref"]]
        elif schema["type"] == "model":
            config = schema.get("config")
            schema = schema["schema"]
        elif schema["type"] in ("function-before", "function-after", "function-wrap"):
            schema = schema["schema"]
        else:
            return None
    if name not in schema["fields"]:
        return None
    field_schema = schema["fields"][name]["schema"]
    if field_schema["type"] == "default":
        field_schema = field_schema["schema"]
    # An after validator can be deferred along with later transformations.
    # The inner schema still checks constraints on the untransformed path value.
    while field_schema["type"] == "function-after" and _reads_parent_data(
        field_schema, by_ref, set()
    ):
        field_schema = field_schema["schema"]
    if _reads_parent_data(field_schema, by_ref, set()):
        return None
    return SchemaValidator(
        core_schema.definitions_schema(field_schema, definitions), config
    )


def validate_standalone_path_field(
    model: type[BaseModel], name: str, value: object
) -> None:
    validator = _standalone_path_validator(model, name)
    if validator is not None:
        validator.validate_python(value)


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


def merge_path_input(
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
    if allowed:
        _visible_path_values(input_model, captured, allowed)
        merged = _validate_path_input(input_model, values, allowed, captured)
    else:
        merged = input_model.model_validate(values)
    if data is not None:
        merged.model_fields_set.intersection_update(
            data.model_fields_set | allowed.keys()
        )
    merged.model_fields_set.update(allowed)
    return merged
