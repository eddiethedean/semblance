"""Validate, project and render responses for generated routes."""

from collections.abc import Callable
from typing import Any

from fastapi import Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from pydantic import BaseModel, TypeAdapter, ValidationError

from semblance._endpoint import EndpointSpec
from semblance._execution import request_security
from semblance.factory import validate_response
from semblance.pagination import PageSlice, PaginatedResponse
from semblance.security import _requires_resource


def render_response(
    spec: EndpointSpec,
    request: Request,
    value: BaseModel | list[BaseModel],
    *,
    validate: bool,
    serialize: bool = False,
    check_public_id: Callable[[BaseModel, Any, Any], None] | None = None,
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
                item for item in value.items if runtime.visible(context, resource=item)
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
                "items" if isinstance(value, (PaginatedResponse, PageSlice)) else None
            )
            result = runtime.project(context, value, items_field=items_field)
            payload = jsonable_encoder(result)
            if check_public_id is not None and isinstance(value, BaseModel):
                check_public_id(value, result, payload)
            return JSONResponse(
                payload,
                status_code=spec.status_code,
                headers={"Cache-Control": "private, no-store"},
            )
    if validate:
        validate_response(annotation, value)
    if serialize:
        adapter: TypeAdapter[Any] = TypeAdapter(annotation)
        validated = adapter.validate_python(value, from_attributes=True)
        payload = adapter.dump_python(validated, mode="json", by_alias=True)
        if check_public_id is not None and isinstance(value, BaseModel):
            check_public_id(value, validated, payload)
        return JSONResponse(payload, status_code=spec.status_code)
    return value
