"""Resolve simulation declarations and mirror their HTTP inputs in FastAPI."""

from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from functools import cache
from inspect import Parameter, Signature, signature, unwrap
from types import UnionType
from typing import (
    Annotated,
    Any,
    Literal,
    Union,
    cast,
    get_args,
    get_origin,
    get_type_hints,
)

from fastapi import Body, Query, Request, params
from fastapi.dependencies.models import Dependant
from fastapi.dependencies.utils import request_params_to_args
from fastapi.routing import APIRoute
from pydantic import BaseModel, Field, create_model, model_validator
from pydantic.fields import FieldInfo
from starlette.datastructures import QueryParams
from starlette.routing import compile_path

from semblance._path_input import path_input_type
from semblance._routing import dependency_graph


def annotation_in(function: Callable[..., Any], annotation: Any) -> Any:
    """Resolve one annotation so an unused return type need not be evaluated."""

    def reference() -> None:
        pass

    reference.__annotations__ = {"value": annotation}
    return get_type_hints(
        reference,
        globalns=getattr(unwrap(function), "__globals__", None),
        include_extras=True,
    )["value"]


def model_type(annotation: Any) -> type[BaseModel] | None:
    if get_origin(annotation) is Annotated:
        return model_type(get_args(annotation)[0])
    if get_origin(annotation) in (UnionType, Union):
        members = [arg for arg in get_args(annotation) if arg is not type(None)]
        if len(members) == 1:
            return model_type(members[0])
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        return annotation
    return None


def _keywords(parameters: Sequence[Parameter]) -> Signature:
    return Signature(
        parameters=[p.replace(kind=Parameter.KEYWORD_ONLY) for p in parameters]
    )


def _probe(
    method: str,
    path: str,
    parameters: Signature,
    dependencies: Sequence[params.Depends],
) -> Dependant:
    def bind() -> None:
        pass

    bind.__signature__ = parameters  # type: ignore[attr-defined]
    return APIRoute(
        path, bind, methods=[method], response_model=None, dependencies=dependencies
    ).dependant


@cache
def _needs_query_alias_fix() -> bool:
    class Sample(BaseModel):
        value: int = Field(0, alias="wire")

    declaration = _keywords(
        [
            Parameter(
                "query", Parameter.KEYWORD_ONLY, annotation=Annotated[Sample, Query()]
            )
        ]
    )
    fields = _probe("GET", "/", declaration, ()).query_params
    values, errors = request_params_to_args(fields, QueryParams("wire=42"))
    return bool(errors or "query" not in values or values["query"].value != 42)


@cache
def _compatible_query_model(model: type[BaseModel]) -> type[BaseModel]:
    aliases = {
        name: field.validation_alias
        for name, field in model.model_fields.items()
        if field.alias != name and isinstance(field.validation_alias, str)
    }
    if not aliases or not _needs_query_alias_fix():
        return model

    def restore_aliases(cls: type[BaseModel], data: Any) -> Any:
        if isinstance(data, dict):
            return {aliases.get(name, name): value for name, value in data.items()}
        return data

    # Older FastAPI extracts the wire aliases, then passes their Python names
    # to validation. Restore aliases without changing the user's model config.
    return create_model(
        model.__name__,
        __base__=model,
        __module__=model.__module__,
        __validators__={
            "_semblance_restore_query_aliases": cast(
                Callable[..., Any], model_validator(mode="before")(restore_aliases)
            )
        },
    )


@dataclass(frozen=True)
class QueryGroup:
    name: str
    model: type[BaseModel]

    def document(
        self, operation: dict[str, Any], document: dict[str, Any], key: str
    ) -> None:
        parameters = operation.get("parameters", [])

        def grouped(parameter: dict[str, Any]) -> bool:
            if parameter["in"] != "query" or parameter["name"] != self.name:
                return False
            schema = parameter.get("schema", {})
            if (ref := schema.get("$ref", "")).startswith("#/components/schemas/"):
                schema = (
                    document.get("components", {})
                    .get("schemas", {})
                    .get(ref.removeprefix("#/components/schemas/"), {})
                )
            return schema.get("type") in ("object",)

        if not any(grouped(p) for p in parameters):
            return
        # FastAPI 0.115 flattens a query model only when it is the sole query
        # parameter in the entire dependency graph.
        schema = self.model.model_json_schema(
            ref_template=f"#/components/schemas/{key}_{{model}}"
        )
        definitions = schema.pop("$defs", {})
        if definitions:
            document.setdefault("components", {}).setdefault("schemas", {}).update(
                {f"{key}_{name}": value for name, value in definitions.items()}
            )
        required = schema.get("required", [])
        expanded = {
            ("query", name): {
                "name": name,
                "in": "query",
                "required": name in required,
                "schema": info,
                **(
                    {"description": info["description"]}
                    if "description" in info
                    else {}
                ),
                **({"deprecated": True} if info.get("deprecated") else {}),
            }
            for name, info in schema.get("properties", {}).items()
        }
        for parameter in parameters:
            if not grouped(parameter):
                expanded[(parameter["in"], parameter["name"])] = parameter
        operation["parameters"] = list(expanded.values())


@dataclass(frozen=True)
class RequestField:
    """One field described by a route or by one of its dependencies."""

    location: Literal["path", "query", "headers", "cookies", "body"]
    alias: str
    info: FieldInfo
    embedded: bool = False


@dataclass(frozen=True)
class RouteBinding:
    signature: Signature
    request_name: str
    dependencies: tuple[params.Depends, ...]
    graph: Dependant
    input_model: type[BaseModel]
    inferred: bool
    scalars: tuple[str, ...]
    query_group: QueryGroup | None
    body: str | None

    def request_fields(self) -> Iterator[RequestField]:
        """Describe the wire inputs without exposing the dependency graph."""
        for node in dependency_graph(self.graph):
            for field in node.path_params:
                yield RequestField("path", field.alias, field.field_info)
            for field in node.query_params:
                model = model_type(field.field_info.annotation)
                if model is None:
                    yield RequestField("query", field.alias, field.field_info)
                else:
                    for name, child in model.model_fields.items():
                        yield RequestField("query", child.alias or name, child)
            for field in node.header_params:
                yield RequestField("headers", field.alias, field.field_info)
            for field in node.cookie_params:
                yield RequestField("cookies", field.alias, field.field_info)
            for field in node.body_params:
                info = field.field_info
                yield RequestField(
                    "body", field.alias, info, getattr(info, "embed", False)
                )

    def bind(self, values: Mapping[str, Any]) -> tuple[BaseModel | None, set[str]]:
        body = values.get(self.body) if self.body is not None else None
        fields = set(body.model_fields_set) if body is not None else set()
        query = values[self.query_group.name] if self.query_group is not None else None
        if not self.inferred:
            return (query if self.query_group is not None else body), fields
        data = {name: values[name] for name in self.scalars}
        for model in (query, body):
            if model is not None:
                data.update(
                    {name: getattr(model, name) for name in type(model).model_fields}
                )
        return self.input_model.model_construct(**data), fields


def _declaration_parameters(
    method: str,
    function: Callable[..., Any],
    explicit: bool,
    path_names: set[str],
) -> list[Parameter]:
    parameters = []
    for parameter in signature(function).parameters.values():
        name = parameter.name
        annotation = parameter.annotation
        if annotation is not Parameter.empty:
            try:
                annotation = annotation_in(function, annotation)
            except (NameError, TypeError, AttributeError, SyntaxError) as exc:
                raise TypeError(
                    f"cannot resolve annotation for parameter {name!r}: {exc}"
                ) from exc
        metadata = (
            get_args(annotation)[1:] if get_origin(annotation) is Annotated else ()
        )
        markers = (*metadata, parameter.default)
        dependency = next((m for m in markers if isinstance(m, params.Depends)), None)
        http = next(
            (m for m in markers if isinstance(m, (params.Param, params.Body))), None
        )
        if dependency is not None:
            if dependency.dependency is None:
                raise TypeError(
                    f"{name!r} needs Depends(callable) or Security(callable)"
                )
            if http is not None:
                raise TypeError(
                    f"{name!r} declares both an HTTP input and a dependency"
                )
        elif explicit:
            if http is not None:
                raise TypeError(
                    f"{name!r} declares an HTTP input alongside input=; use one request declaration"
                )
            continue
        elif annotation is Parameter.empty:
            raise TypeError(f"add a type annotation to {name!r}")
        if parameter.kind in (
            Parameter.POSITIONAL_ONLY,
            Parameter.VAR_POSITIONAL,
            Parameter.VAR_KEYWORD,
        ):
            raise TypeError(f"{name!r} must be a named parameter")
        if dependency is None and model_type(annotation) is not None:
            if http is None and method == "GET" and name not in path_names:
                raise TypeError(
                    f"declare the GET model {name!r} with Annotated[Model, Query()]"
                )
            if isinstance(http, (params.Header, params.Cookie, params.Form)):
                raise TypeError(
                    f"{name!r} requires a scalar header or cookie or a JSON body"
                )
        parameters.append(parameter.replace(annotation=annotation))

    return parameters


def _query_group(
    parameters: list[Parameter],
    method: str,
    explicit: type[BaseModel] | None,
    path_fields: set[str],
) -> QueryGroup | None:
    group: QueryGroup | None = None
    if explicit is not None:
        legacy = "query" if method == "GET" else "body"
        names = {parameter.name for parameter in parameters}
        while legacy in names:
            legacy = f"_{legacy}"
        if method == "GET":
            group = QueryGroup(legacy, explicit)
            legacy_annotation: Any = Annotated[
                path_input_type(_compatible_query_model(explicit), path_fields), Query()
            ]
        elif method == "DELETE":
            legacy_annotation = Annotated[
                path_input_type(explicit, path_fields) | None, Body()
            ]
        else:
            legacy_annotation = path_input_type(explicit, path_fields)
        parameters.append(
            Parameter(
                legacy,
                Parameter.KEYWORD_ONLY,
                annotation=legacy_annotation,
                default=None if method == "DELETE" else Parameter.empty,
            )
        )
    else:
        for index, parameter in enumerate(parameters):
            annotation = parameter.annotation
            model = model_type(annotation)
            metadata = (
                get_args(annotation)[1:] if get_origin(annotation) is Annotated else ()
            )
            if model is None or not any(
                isinstance(m, params.Query) for m in (*metadata, parameter.default)
            ):
                continue
            base = get_args(annotation)[0] if metadata else annotation
            default = parameter.default
            if (
                group is not None
                or base is not model
                or default is not Parameter.empty
                and (not isinstance(default, params.Query) or not default.is_required())
            ):
                raise TypeError("declare one required grouped query model with Query()")
            group = QueryGroup(parameter.name, model)
            compatible = _compatible_query_model(model)
            if compatible is not model:
                replacement = (
                    Annotated[compatible, *metadata] if metadata else compatible
                )
                parameters[index] = parameter.replace(annotation=replacement)

    return group


def _validate_wire_parameters(
    nodes: Sequence[Dependant],
    group: QueryGroup | None,
) -> None:
    root = nodes[0]
    origins: dict[tuple[str, str], tuple[Any, ...]] = {}
    for node in nodes:
        grouped = group if node is root else None
        for location, parameters_in_location in (
            ("path", node.path_params),
            ("query", node.query_params),
            ("header", node.header_params),
            ("cookie", node.cookie_params),
        ):
            for field in parameters_in_location:
                resolved: list[tuple[str, FieldInfo]] = [
                    (field.alias, field.field_info)
                ]
                if grouped and location == "query" and field.name == grouped.name:
                    resolved = [
                        (f.alias or n, f) for n, f in grouped.model.model_fields.items()
                    ]
                for alias, info in resolved:
                    key = (location, alias.lower() if location == "header" else alias)
                    shape = (
                        info.annotation,
                        info.is_required(),
                        info.default,
                        info.metadata,
                    )
                    if key in origins and origins[key] != shape:
                        raise TypeError(
                            f"conflicting {location} declarations for {alias!r}"
                        )
                    origins[key] = shape


def resolve_binding(
    method: str,
    path: str,
    function: Callable[..., Any],
    explicit: type[BaseModel] | None,
    dependencies: Sequence[params.Depends],
) -> RouteBinding:
    _, _, path_converters = compile_path(path)
    if any(
        not isinstance(d, params.Depends) or d.dependency is None for d in dependencies
    ):
        raise TypeError(
            "dependencies must contain Depends(callable) or Security(callable)"
        )
    path_names = set(path_converters)
    parameters = _declaration_parameters(
        method, function, explicit is not None, path_names
    )
    group = _query_group(parameters, method, explicit, path_names)
    if any(not dependency.use_cache for dependency in dependencies):
        # Some FastAPI versions discard use_cache on decorator dependencies.
        # Leading dependency parameters preserve their order and cache settings.
        used = {parameter.name for parameter in parameters}
        guards = []
        for index, dependency in enumerate(dependencies):
            name = f"_semblance_guard_{index}"
            while name in used:
                name = f"_{name}"
            guards.append(
                Parameter(
                    name, Parameter.KEYWORD_ONLY, annotation=Any, default=dependency
                )
            )
        parameters = guards + parameters
        dependencies = ()

    request_name = "_semblance_request"
    while any(p.name == request_name for p in parameters):
        request_name = f"_{request_name}"
    parameters.append(
        Parameter(request_name, Parameter.KEYWORD_ONLY, annotation=Request)
    )
    bound = _keywords(parameters)
    graph = _probe(method, path, bound, dependencies)
    nodes = list(dependency_graph(graph))
    body_fields = {
        (
            id(node.call),
            field.name,
        ): f"{getattr(node.call, '__name__', type(node.call).__name__)}.{field.name}"
        for node in nodes
        for field in node.body_params
    }
    if len(body_fields) > 1:
        raise TypeError(
            f"declare a single JSON body; found {', '.join(body_fields.values())}"
        )
    body_field = next(iter(graph.body_params), None)
    body = body_field.name if body_field is not None else None
    query_fields = [
        field
        for field in graph.query_params
        if group is None or field.name != group.name
    ]
    if group is not None:
        if query_fields:
            raise TypeError(
                "use a grouped Query() model or individual query parameters"
            )
        if group.model.model_config.get("extra") == "forbid" and any(
            n.query_params for n in nodes[1:]
        ):
            raise TypeError(
                'a dependency also declares query parameters; use scalar queries or a query model without extra="forbid"'
            )

    if explicit is not None:
        return RouteBinding(
            bound,
            request_name,
            tuple(dependencies),
            graph,
            explicit,
            False,
            (),
            group,
            body,
        )
    path_fields = {field.name: field for field in graph.path_params}
    for name in path_converters:
        if name not in path_fields:
            raise TypeError(
                f"declare the typed path parameter {name!r} directly on the route"
            )
        if path_fields[name].alias != name:
            raise TypeError(
                f"Path(alias=...) for {name!r} must match the path template"
            )
    if graph.response_param_name or graph.background_tasks_param_name:
        raise TypeError("declare response settings on the decorator")
    all_scalars = [
        *graph.path_params,
        *query_fields,
        *graph.header_params,
        *graph.cookie_params,
    ]
    _validate_wire_parameters(nodes, group)

    for field in all_scalars:
        if field.name.startswith("_"):
            raise TypeError(
                f"inferred request field {field.name!r} cannot start with an underscore"
            )
    fields: dict[str, Any] = {
        field.name: (field.field_info.rebuild_annotation(), ...)
        for field in all_scalars
    }
    models = []
    if group is not None:
        if len({f.alias or n for n, f in group.model.model_fields.items()}) != len(
            group.model.model_fields
        ):
            raise TypeError("grouped query fields must use distinct wire names")
        models.append(group.model)
    if body_field is not None:
        model = model_type(body_field.field_info.annotation)
        if (
            model is None
            or isinstance(body_field.field_info, params.Form)
            or method == "GET"
        ):
            raise TypeError(
                "declare one Pydantic JSON body on POST, PUT, PATCH, or DELETE"
            )
        models.append(model)
    for model in models:
        for name, model_field in model.model_fields.items():
            if name in fields:
                raise TypeError(
                    f"ambiguous simulation field {name!r} across request inputs"
                )
            fields[name] = (model_field.rebuild_annotation(), ...)
    callable_name = getattr(function, "__name__", type(function).__name__)
    input_model = create_model(f"{callable_name}Inputs", **fields)
    return RouteBinding(
        bound,
        request_name,
        tuple(dependencies),
        graph,
        input_model,
        True,
        tuple(f.name for f in all_scalars),
        group,
        body,
    )


def _patch_embedded_body(
    document: dict[str, Any], operation: dict[str, Any], binding: RouteBinding
) -> None:
    body = next(
        (
            field
            for node in dependency_graph(binding.graph)
            for field in node.body_params
        ),
        None,
    )
    if (
        body is None
        or not getattr(body.field_info, "embed", False)
        or body.alias == body.name
    ):
        return

    # FastAPI 0.115 binds the envelope under the alias but creates its OpenAPI
    # component with the Python name. Newer FastAPI already uses the wire key.
    envelope = (
        operation.get("requestBody", {})
        .get("content", {})
        .get("application/json", {})
        .get("schema", {})
    )
    ref = envelope.get("$ref", "")
    if ref.startswith("#/components/schemas/"):
        envelope = (
            document.get("components", {})
            .get("schemas", {})
            .get(ref.removeprefix("#/components/schemas/"), {})
        )
    properties = envelope.get("properties", {})
    if body.name in properties and body.alias not in properties:
        properties[body.alias] = properties.pop(body.name)
        if "required" in envelope:
            envelope["required"] = [
                body.alias if name == body.name else name
                for name in envelope["required"]
            ]


def patch_request_schema(
    document: dict[str, Any], bindings: Mapping[tuple[str, str], RouteBinding]
) -> dict[str, Any]:
    for index, ((method, path), binding) in enumerate(bindings.items()):
        operation = document.get("paths", {}).get(path, {}).get(method.lower())
        if operation is None:
            continue
        if binding.query_group is not None:
            binding.query_group.document(operation, document, f"SemblanceQuery{index}")
        _patch_embedded_body(document, operation, binding)
    return document
