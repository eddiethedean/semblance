"""Compile one route declaration into a complete simulation spec."""

from collections.abc import Callable, Sequence
from functools import reduce
from inspect import Signature
from operator import or_
from types import GenericAlias
from typing import Any, Unpack, cast, get_args, get_origin

from fastapi import params
from pydantic import BaseModel
from starlette.routing import compile_path

from semblance._endpoint import _OMITTED, EndpointOptions, EndpointSpec, _Omitted
from semblance._oauth_dependency import OAuthGuard
from semblance._path_input import path_input_type
from semblance._route_signature import annotation_in, model_type, resolve_binding
from semblance._routing import dependency_graph, legacy_path_params, stateful_item_path
from semblance.pagination import PageSlice, PaginatedResponse, is_page_slice_output
from semblance.security import SecurityProfile, _guard_requirements, _policy_selection


def compile_endpoint(
    path: str,
    method: str,
    func: Callable[..., Any],
    input_model: type[BaseModel] | _Omitted,
    output: type | None | _Omitted,
    *,
    response_model: type | None | _Omitted,
    status_code: int | None,
    dependencies: Sequence[params.Depends],
    profile: SecurityProfile | None,
    stateful: bool,
    **options: Unpack[EndpointOptions],
) -> EndpointSpec:
    oauth = options.get("oauth")
    bearer_tokens = options.get("bearer_tokens")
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
            wrap_explicit=lambda model: path_input_type(model, path),
        )
        operation = f"{method} {path}"
        selection = _policy_selection(binding.graph, operation)
        if selection is not None:
            selection.validate(profile, operation)
        guard_schemas, _ = _guard_requirements(binding.graph)
        if profile is not None:
            for name, schema in guard_schemas.items():
                scheme = profile.schemes.get(name)
                if scheme is not None and scheme.schema() != schema:
                    raise TypeError(f"conflicting OpenAPI security scheme {name!r}")
        standalone_oauth = any(
            isinstance(node.call, OAuthGuard)
            for node in dependency_graph(binding.graph)
        )
        if (selection is not None and (oauth is not None or bearer_tokens)) or (
            standalone_oauth
            and (
                oauth is not None
                or bearer_tokens
                or profile is not None
                and profile.policy_for(operation) is not None
            )
        ):
            raise TypeError("competing route credential declarations")
        annotation, status, legacy = _resolve_response(
            method,
            path,
            func,
            explicit is not None,
            output,
            response_model,
            status_code,
            stateful=stateful,
        )
    except (AssertionError, TypeError, ValueError) as exc:
        raise TypeError(f"{method} {path}: {exc}") from exc
    spec = EndpointSpec(
        path=path,
        methods=[method],
        input_model=binding.input_model,
        output_annotation=annotation,
        handler=func,
        status_code=status,
        binding=binding,
        legacy_models=legacy,
        **options,
    )
    spec.response_model = _response_schema(spec, profile)
    return spec


def _resolve_response(
    method: str,
    path: str,
    func: Callable[..., Any],
    explicit_input: bool,
    output: type | None | _Omitted,
    response_model: type | None | _Omitted,
    status: int | None,
    *,
    stateful: bool,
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
    legacy_delete = method == "DELETE" and explicit_input and response_model is _OMITTED
    legacy = (
        explicit_input
        and response_model is _OMITTED
        and status is None
        and (output is not _OMITTED or legacy_delete)
    )
    inferred = response_model is _OMITTED and output is _OMITTED and not legacy_delete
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
        else legacy_path_params(path)
    )
    deleting_item = stateful and method == "DELETE" and bool(params_in_path)
    if deleting_item and output_type is not None and not legacy:
        raise TypeError("stateful item DELETE requires status_code=204 and -> None")
    empty = output_type is None or deleting_item
    if status is not None and (status == 204) != empty:
        raise TypeError(
            "status_code=204 requires an empty response, and empty responses require 204"
        )
    if stateful and method in {"POST", "PUT", "PATCH"} and not legacy:
        if model_type(output_type) is None or issubclass(
            output_type, (PaginatedResponse, PageSlice)
        ):
            raise TypeError("stateful writes require a single record response model")
        if method != "POST" or params_in_path:
            item = stateful_item_path(path)
            if item is None:
                raise TypeError(
                    "stateful writes require one trailing path ID parameter"
                )
            if item[1] not in output_type.model_fields:
                raise TypeError(
                    f"the stateful response model must declare the Python field {item[1]!r}"
                )
    if deleting_item and not legacy and stateful_item_path(path) is None:
        raise TypeError("stateful deletion requires one trailing path ID parameter")
    return (
        output_type,
        status if status is not None else 204 if empty else 200,
        legacy,
    )


def _response_schema(spec: EndpointSpec, profile: SecurityProfile | None) -> Any:
    annotation = spec.output_annotation
    if spec.status_code == 204:
        return None
    if annotation is None or profile is None:
        return annotation
    policy = profile.policy_for(f"{spec.methods[0]} {spec.path}")
    if policy is None or not policy.response_projections:
        return annotation
    shapes: list[Any] = []
    for projection in policy.response_projections:
        model = projection.model
        if get_origin(annotation) is list:
            shapes.append(GenericAlias(list, model))
        elif is_page_slice_output(annotation):
            shapes.append(cast(Any, PageSlice)[model])
        elif isinstance(annotation, type) and issubclass(annotation, PaginatedResponse):
            shapes.append(cast(Any, PaginatedResponse)[model])
        else:
            shapes.append(model)
    return reduce(or_, shapes)
