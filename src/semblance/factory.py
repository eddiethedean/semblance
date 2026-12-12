"""
Polyfactory integration layer.

Builds response instances from output models using overrides produced by the
resolver. Supports single model, list[model], and PaginatedResponse[model]
outputs. Handles nested models, ComputedFrom, filter_by, and determinism via seed.
"""

from collections.abc import Callable
from copy import deepcopy
from random import Random
from typing import Any, cast, get_origin

from polyfactory.factories.pydantic_factory import ModelFactory, PydanticFieldMeta
from pydantic import BaseModel, ValidationError
from pydantic_core import SchemaValidator, core_schema
from starlette.requests import Request

from semblance.pagination import DEFAULT_MAX_GENERATION_ATTEMPTS, PaginatedResponse
from semblance.resolver import _NestedList, get_output_model_for_type, resolve_overrides


class ListGenerationLimitError(ValueError):
    """Raised when a generated list would exceed its configured work budget."""


def _check_generation_budget(
    count: int, filter_by: str | None, max_generation_attempts: int
) -> None:
    if type(max_generation_attempts) is not int or max_generation_attempts <= 0:
        raise ValueError("max_generation_attempts must be a positive integer")
    attempts = max(0, count) * (5 if filter_by else 1)
    if attempts > max_generation_attempts:
        raise ListGenerationLimitError(
            f"Requested list requires up to {attempts:,} generation attempts; "
            f"the configured maximum is {max_generation_attempts:,}. Reduce the "
            "requested list size or increase max_generation_attempts."
        )


def _split_computed(
    overrides: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
    rest: dict[str, Any] = {}
    computed: dict[str, dict[str, Any]] = {}
    for key, value in overrides.items():
        if isinstance(value, dict) and "_computed" in value and "_fn" in value:
            computed[key] = value
        else:
            rest[key] = value
    return rest, computed


def _model_fields_validator(output_model: type[BaseModel]) -> SchemaValidator:
    """Compile the field validators and input normalization for a model."""
    schema = output_model.__pydantic_core_schema__
    definitions: list[core_schema.CoreSchema] = []
    if schema["type"] == "definitions":
        definitions = schema["definitions"]
        schema = schema["schema"]
    if schema["type"] == "definition-ref":
        ref = schema["schema_ref"]
        schema = next(item for item in definitions if item.get("ref") == ref)
    while schema["type"] in {"function-after", "function-wrap"}:
        schema = schema["schema"]
    model = cast(core_schema.ModelSchema, schema)
    return SchemaValidator(
        core_schema.definitions_schema(model["schema"], definitions),
        config=model.get("config"),
    )


def _build_with_computed(
    output_model: type[BaseModel],
    overrides: dict[str, Any],
    seed: int | None,
) -> BaseModel:
    rest, computed = _split_computed(overrides)
    resolved = _evaluate_overrides(rest, output_model, seed=seed)
    factory_class = ModelFactory.create_factory(output_model)
    if seed is not None:
        factory_class.seed_random(seed)
    if not computed:
        return cast(BaseModel, factory_class.build(**resolved))

    # Keep the original generated inputs for final validation, including when
    # a validator mutates its input.
    data = factory_class.process_kwargs(**resolved)
    fields_validator: SchemaValidator | None = None
    try:
        values = dict(output_model.model_validate(deepcopy(data)))
    except ValidationError:
        # Generated placeholders can violate a model-level invariant that
        # only holds after the computed fields have been populated.
        fields_validator = _model_fields_validator(output_model)
        values, _, _ = fields_validator.validate_python(deepcopy(data))

    pending_validation: set[str] = set()
    for key, spec in computed.items():
        dependencies = spec["_computed"]
        if pending_validation.intersection(dependencies):
            # Model-level invariants can depend on computed fields that are
            # still pending. Run those checks on the finished response.
            if fields_validator is None:
                fields_validator = _model_fields_validator(output_model)
            fields, _, _ = fields_validator.validate_python(deepcopy(data))
            values.update((name, fields[name]) for name in pending_validation)
            pending_validation.clear()
        data[key] = spec["_fn"](*(values[name] for name in dependencies))
        pending_validation.add(key)
    return output_model.model_validate(data)


def _build_nested_list(
    output_model: type[BaseModel], name: str, spec: _NestedList, seed: int | None
) -> tuple[str, Any]:
    """Let Polyfactory choose the list shape and build each item with its links."""
    item_overrides: dict[str, Any] | None = None
    seed_rng = Random(seed) if seed is not None else None

    class ItemFactory(ModelFactory[BaseModel]):
        __model__ = spec.item_model

        @classmethod
        def build(cls, factory_use_construct: bool = False, **kwargs: Any) -> BaseModel:
            nonlocal item_overrides
            if item_overrides is None:
                item_overrides = spec.resolve(seed)
            item_seed = seed_rng.getrandbits(64) if seed_rng is not None else None
            return _build_with_computed(spec.item_model, item_overrides, item_seed)

    factory = ModelFactory.create_factory(
        output_model, __base_factory_overrides__={spec.item_model: ItemFactory}
    )
    if seed is not None:
        factory.seed_random(seed)
    config = output_model.model_config
    meta = PydanticFieldMeta.from_field_info(
        field_info=output_model.model_fields[name],
        field_name=name,
        use_alias=not (
            config.get("populate_by_name") or config.get("validate_by_name")
        ),
    )
    return meta.name, factory.get_field_value(meta)


def _evaluate_overrides(
    overrides: dict[str, Any],
    output_model: type[BaseModel],
    seed: int | None = None,
) -> dict[str, Any]:
    """Replace callables and nested specs in overrides with their resolved values."""
    result: dict[str, Any] = {}
    computed: dict[str, tuple[tuple[str, ...], Any]] = {}

    for key, value in overrides.items():
        if isinstance(value, dict) and "_computed" in value and "_fn" in value:
            computed[key] = (value["_computed"], value["_fn"])
        elif isinstance(value, dict) and "_nested" in value and "_overrides" in value:
            nested_model = value["_nested"]
            nested_overrides = value["_overrides"]
            result[key] = _build_with_computed(nested_model, nested_overrides, seed)
        elif isinstance(value, _NestedList):
            field_name, items = _build_nested_list(output_model, key, value, seed)
            result[field_name] = items
        elif callable(value) and not isinstance(value, type):
            result[key] = value()
        else:
            result[key] = value

    for key, (dep_fields, fn) in computed.items():
        dep_values = [result[f] for f in dep_fields]
        result[key] = fn(*dep_values)

    return result


def build_one(
    output_model: type[BaseModel],
    input_model: type[BaseModel],
    input_instance: BaseModel,
    seed: int | None = None,
    request: Request | None = None,
) -> BaseModel:
    """Build a single instance of output_model with dependencies from input_instance."""
    overrides = resolve_overrides(
        output_model, input_model, input_instance, seed=seed, request=request
    )
    return _build_with_computed(output_model, overrides, seed)


def build_list(
    output_model: type[BaseModel],
    input_model: type[BaseModel],
    input_instance: BaseModel,
    count: int = 5,
    seed: int | None = None,
    filter_by: str | None = None,
    request: Request | None = None,
    max_generation_attempts: int = DEFAULT_MAX_GENERATION_ATTEMPTS,
    item_visible: Callable[[BaseModel], bool] | None = None,
) -> list[BaseModel]:
    """Build a list of instances of output_model with dependencies from input_instance."""
    _check_generation_budget(count, filter_by, max_generation_attempts)
    overrides = resolve_overrides(
        output_model, input_model, input_instance, seed=seed, request=request
    )

    if count <= 0:
        return []
    target_val = input_instance.model_dump().get(filter_by) if filter_by else None
    attempts = count * 5 if filter_by else count
    if item_visible is not None:
        attempts = max_generation_attempts

    seed_rng = Random(seed) if seed is not None else None
    result: list[BaseModel] = []
    for attempt in range(attempts):
        candidate_seed = (
            seed_rng.getrandbits(64) if attempt and seed_rng is not None else seed
        )
        item = _build_with_computed(output_model, overrides, candidate_seed)
        if filter_by and getattr(item, filter_by, None) != target_val:
            continue
        if item_visible is not None and not item_visible(item):
            continue
        result.append(item)
        if len(result) >= count:
            break
    return result


def _get_paginated_inner(annotation: type) -> type[BaseModel] | None:
    """Extract inner model from PaginatedResponse[Model]."""
    try:
        if not issubclass(annotation, PaginatedResponse):
            return None
    except TypeError:
        return None
    # PaginatedResponse[User] has items: list[User]; extract User
    items_field = annotation.model_fields.get("items")
    if items_field is None:
        return None
    items_annotation = getattr(items_field, "annotation", None)
    if items_annotation is None:
        return None
    origin = get_origin(items_annotation)
    if origin is list:
        args = getattr(items_annotation, "__args__", ())
        if args and isinstance(args[0], type) and issubclass(args[0], BaseModel):
            return args[0]
    return None


def build_response(
    output_annotation: type,
    input_model: type[BaseModel],
    input_instance: BaseModel,
    list_count: int = 5,
    seed: int | None = None,
    filter_by: str | None = None,
    request: Request | None = None,
    max_generation_attempts: int = DEFAULT_MAX_GENERATION_ATTEMPTS,
    item_visible: Callable[[BaseModel], bool] | None = None,
) -> BaseModel | list[BaseModel]:
    """
    Build the response according to output_annotation.

    Handles single model, list[model], and PaginatedResponse[model].
    Uses input_instance for link resolution; list_count and filter_by
    affect list generation.
    """
    # PaginatedResponse[Model]
    inner = _get_paginated_inner(output_annotation)
    if inner is not None:
        input_data = input_instance.model_dump()
        try:
            limit = int(input_data.get("limit", 10))
        except (TypeError, ValueError):
            limit = 10
        try:
            offset = int(input_data.get("offset", 0))
        except (TypeError, ValueError):
            offset = 0
        limit = max(1, limit)
        offset = max(0, offset)
        all_items = build_list(
            inner,
            input_model,
            input_instance,
            count=offset + limit,
            seed=seed,
            filter_by=filter_by,
            request=request,
            max_generation_attempts=max_generation_attempts,
            item_visible=item_visible,
        )
        items = all_items[offset : offset + limit]
        total = len(all_items)
        return PaginatedResponse(items=items, total=total, limit=limit, offset=offset)

    # list[Model]
    origin = get_origin(output_annotation)
    if origin is list:
        model = get_output_model_for_type(output_annotation)
        if model is None:
            raise TypeError(
                f"Invalid output type {output_annotation!r}. "
                "Use list[SomeModel] where SomeModel is a Pydantic BaseModel."
            )
        return build_list(
            model,
            input_model,
            input_instance,
            count=list_count,
            seed=seed,
            filter_by=filter_by,
            request=request,
            max_generation_attempts=max_generation_attempts,
            item_visible=item_visible,
        )

    # Single Model
    model = get_output_model_for_type(output_annotation)
    if model is None:
        raise TypeError(
            f"Invalid output type {output_annotation!r}. "
            "Use a Pydantic BaseModel or list[SomeModel] for output."
        )
    return build_one(model, input_model, input_instance, seed=seed, request=request)


def validate_response(
    output_annotation: type,
    instance: BaseModel | list[BaseModel],
) -> None:
    """
    Validate that instance conforms to output_annotation.
    Raises ValidationError on mismatch. For list/PaginatedResponse,
    validates the structure and each item.
    """
    from pydantic import TypeAdapter

    adapter: TypeAdapter[Any] = TypeAdapter(output_annotation)
    adapter.validate_python(instance)
