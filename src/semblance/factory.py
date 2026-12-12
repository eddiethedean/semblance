"""
Polyfactory integration layer.

Builds response instances from output models using overrides produced by the
resolver. Supports single model, list[model], and PaginatedResponse[model]
outputs. Handles nested models, ComputedFrom, filter_by, and determinism via seed.
"""

from collections.abc import Callable
from copy import deepcopy
from random import Random
from typing import TYPE_CHECKING, Any, TypeVar, cast, get_args, get_origin

from polyfactory.factories.base import BaseFactory
from polyfactory.factories.pydantic_factory import ModelFactory, PydanticFieldMeta
from polyfactory.field_meta import FieldMeta, Null
from pydantic import AliasChoices, BaseModel, ValidationError
from pydantic.fields import FieldInfo
from pydantic_core import SchemaValidator, core_schema
from starlette.requests import Request

from semblance.pagination import DEFAULT_MAX_GENERATION_ATTEMPTS, PaginatedResponse
from semblance.resolver import (
    _NestedListField,
    get_output_model_for_type,
    resolve_overrides,
)

if TYPE_CHECKING:
    from polyfactory.factories.base import BuildContext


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


def _model_fields_validator(
    output_model: type[BaseModel], *, only_field: str | None = None
) -> SchemaValidator:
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
    fields_schema = model["schema"]
    if only_field is not None:
        # A custom build returned validated siblings. Keep them available to
        # field validators without applying their transformations again.
        model_fields = cast(core_schema.ModelFieldsSchema, fields_schema)
        fields_schema = {
            **model_fields,
            "fields": {
                name: core_schema.model_field(
                    field["schema"] if name == only_field else core_schema.any_schema()
                )
                for name, field in model_fields["fields"].items()
            },
        }
    return SchemaValidator(
        core_schema.definitions_schema(fields_schema, definitions),
        config=model.get("config"),
    )


def _factory_fields(
    output_model: type[BaseModel], factory: type[BaseFactory[BaseModel]]
) -> dict[str, FieldMeta]:
    fields = {field.name: field for field in factory.get_model_fields()}
    model_fields = output_model.model_fields
    if not any(
        field.alias or field.validation_alias for field in model_fields.values()
    ):
        return fields
    # Ask the installed Polyfactory version which input names it uses for
    # aliases. Its standard factory preserves Pydantic's declaration order.
    standard = ModelFactory.create_factory(
        output_model, __by_name__=getattr(factory, "__by_name__", False)
    )
    result = {}
    for name, default in zip(model_fields, standard.get_model_fields(), strict=True):
        alias = model_fields[name].validation_alias
        validation_names = alias.choices if isinstance(alias, AliasChoices) else [alias]
        for input_name in (default.name, *validation_names, name):
            if isinstance(input_name, str) and input_name in fields:
                result[name] = fields[input_name]
                break
    return result


def _build_with_computed(
    output_model: type[BaseModel],
    overrides: dict[str, Any],
    seed: int | None,
    *,
    factory_class: type[BaseFactory[BaseModel]] | None = None,
    build_kwargs: dict[str, Any] | None = None,
) -> BaseModel:
    rest, computed = _split_computed(overrides)
    if factory_class is None:
        factory_class = ModelFactory.create_factory(output_model)
    kwargs = dict(build_kwargs or {})
    resolved = _evaluate_overrides(
        rest, output_model, seed, kwargs.get("_build_context"), factory_class
    )
    custom_build = getattr(factory_class.build, "__func__", None) is not getattr(
        ModelFactory.build, "__func__"
    )
    computed_inputs: dict[str, tuple[Any, ...]] = {}
    if computed:
        # Run the calculation after the custom build method has supplied its
        # inputs, before Polyfactory validates the final model.
        def process_kwargs(
            cls: type[BaseFactory[BaseModel]], **build_inputs: Any
        ) -> dict[str, Any]:
            parent = cast(Any, super(computed_factory, cls))
            data = parent.process_kwargs(**build_inputs)
            return _apply_computed(
                output_model, fields, computed, data, computed_inputs
            )

        computed_factory = factory_class.create_factory(
            output_model,
            __set_as_default_factory_for_type__=False,
            process_kwargs=classmethod(process_kwargs),
        )
        factory_class = computed_factory
    if seed is not None:
        factory_class.seed_random(seed)
    fields = _factory_fields(output_model, factory_class) if overrides else {}
    kwargs.update((fields[name].name, value) for name, value in resolved.items())
    result = factory_class.build(**kwargs)
    if computed and custom_build:
        return _refresh_computed(result, computed, computed_inputs)
    return result


def _apply_computed(
    output_model: type[BaseModel],
    fields: dict[str, FieldMeta],
    computed: dict[str, dict[str, Any]],
    data: dict[str, Any],
    computed_inputs: dict[str, tuple[Any, ...]],
) -> dict[str, Any]:
    # Keep the original generated inputs for final validation, including when
    # a validator mutates its input.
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
            validated_fields, _, _ = fields_validator.validate_python(deepcopy(data))
            values.update((name, validated_fields[name]) for name in pending_validation)
            pending_validation.clear()
        inputs = tuple(values[name] for name in dependencies)
        computed_inputs[key] = inputs
        data[fields[key].name] = spec["_fn"](*inputs)
        pending_validation.add(key)
    return data


def _refresh_computed(
    result: BaseModel,
    computed: dict[str, dict[str, Any]],
    computed_inputs: dict[str, tuple[Any, ...]],
) -> BaseModel:
    """Update links if a custom build supplied or changed their dependencies."""
    values = dict(result)
    updates = {}
    output_model = type(result)
    for key, spec in computed.items():
        inputs = tuple(values[name] for name in spec["_computed"])
        if key in computed_inputs and inputs == computed_inputs[key]:
            continue
        values[key] = spec["_fn"](*inputs)
        validator = _model_fields_validator(output_model, only_field=key)
        validated, _, _ = validator.validate_python(values)
        values[key] = updates[key] = validated[key]
    if updates:
        return output_model.model_validate(result.model_copy(update=updates))
    return result


_FactoryModel = TypeVar("_FactoryModel")


def _build_nested_list(
    output_model: type[BaseModel],
    name: str,
    spec: _NestedListField,
    seed: int | None,
    build_context: "BuildContext | None",
    parent_factory: type[BaseFactory[BaseModel]],
) -> Any:
    """Keep Polyfactory's list and union selection and wrap its model factories."""
    model_overrides: dict[type[BaseModel], dict[str, Any]] = {}
    seed_rng = Random(seed) if seed is not None else None

    def get_or_create_factory(
        cls: type[BaseFactory[BaseModel]], model: type[_FactoryModel]
    ) -> type[BaseFactory[_FactoryModel]]:
        parent = cast(Any, super(list_factory, cls))
        native = cast(
            type[BaseFactory[_FactoryModel]], parent._get_or_create_factory(model)
        )
        if model not in spec.models:
            return native

        item_model = cast(type[BaseModel], model)
        item_factory = cast(
            type[BaseFactory[BaseModel]],
            native.create_factory(model, __set_as_default_factory_for_type__=False),
        )

        def build(
            cls: type[BaseFactory[_FactoryModel]],
            factory_use_construct: bool = False,
            **kwargs: Any,
        ) -> BaseModel:
            if item_model not in model_overrides:
                model_overrides[item_model] = spec.resolve(item_model, seed)
            if factory_use_construct:
                kwargs["factory_use_construct"] = True
            item_seed = seed_rng.getrandbits(64) if seed_rng is not None else None
            return _build_with_computed(
                item_model,
                deepcopy(model_overrides[item_model]),
                item_seed,
                factory_class=item_factory,
                build_kwargs=kwargs,
            )

        return native.create_factory(
            model,
            __set_as_default_factory_for_type__=False,
            build=classmethod(build),
        )

    list_factory = parent_factory.create_factory(
        output_model,
        __set_as_default_factory_for_type__=False,
        _get_or_create_factory=classmethod(get_or_create_factory),
    )
    if seed is not None:
        list_factory.seed_random(seed)
    field = _factory_fields(output_model, list_factory)[name]
    if build_context is None:  # Older Polyfactory versions lack this keyword.
        info = output_model.model_fields[name]
        branches = [arg for arg in get_args(info.annotation) if arg is not type(None)]
        if len(branches) > 1:
            if list_factory.should_set_none_value(field):
                return None
            # Older versions select a union branch but then pass the whole
            # union's metadata to the list generator. Build metadata for the
            # selected branch so it has the correct list item type.
            branch = list_factory.__random__.choice(branches)
            branch_info = FieldInfo.merge_field_infos(
                info, FieldInfo.from_annotation(branch)
            )
            field = PydanticFieldMeta.from_field_info(
                field_name=field.name,
                field_info=branch_info,
                use_alias=False,
                **{
                    "random": list_factory.__random__,
                    "randomize_collection_length": list_factory.__randomize_collection_length__,
                    "min_collection_length": list_factory.__min_collection_length__,
                    "max_collection_length": list_factory.__max_collection_length__,
                },
            )
        return list_factory.get_field_value(field)
    return list_factory.get_field_value(field, build_context=build_context)


def _evaluate_overrides(
    overrides: dict[str, Any],
    output_model: type[BaseModel],
    seed: int | None,
    build_context: "BuildContext | None",
    factory_class: type[BaseFactory[BaseModel]],
) -> dict[str, Any]:
    """Replace callables and nested specs in overrides with their resolved values."""
    result: dict[str, Any] = {}
    list_seeds = Random(seed) if seed is not None else None

    # Overrides run before Polyfactory records the enclosing model. Mirror that
    # step on a copy so recursive fields see their ancestors but not siblings.
    nested_kwargs = None
    if hasattr(ModelFactory, "_get_build_context"):
        build_context = ModelFactory._get_build_context(build_context)
        build_context["seen_models"].add(output_model)
        nested_kwargs = {"_build_context": build_context}

    for key, value in overrides.items():
        if isinstance(value, dict) and "_nested" in value and "_overrides" in value:
            nested_model = value["_nested"]
            nested_overrides = value["_overrides"]
            result[key] = _build_with_computed(
                nested_model, nested_overrides, seed, build_kwargs=nested_kwargs
            )
        elif isinstance(value, _NestedListField):
            list_seed = list_seeds.getrandbits(64) if list_seeds is not None else None
            items = _build_nested_list(
                output_model, key, value, list_seed, build_context, factory_class
            )
            if items is not Null:
                result[key] = items
        elif callable(value) and not isinstance(value, type):
            result[key] = value()
        else:
            result[key] = value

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
