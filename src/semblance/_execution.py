"""Bind requests and execute read and generation operations for simulated routes."""

import asyncio
import hmac
import random
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, NoReturn, cast, get_origin

from fastapi import HTTPException, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from pydantic import BaseModel, TypeAdapter, ValidationError

from semblance._collections import ItemIdentity
from semblance._endpoint import EndpointSpec
from semblance._path_input import merge_path_input
from semblance.authorization import read_bearer_token
from semblance.factory import (
    ListGenerationLimitError,
    build_response,
    validate_response,
)
from semblance.pagination import PageSlice, PaginatedResponse, is_page_slice_output
from semblance.rate_limit import RateLimiter
from semblance.resolver import get_output_model_for_type
from semblance.security import SecurityContext, SecurityRuntime, _requires_resource
from semblance.state import StatefulStore


@dataclass(frozen=True)
class Simulation:
    """Settings for execution and shared counters from the builder."""

    seed: int | None
    default_list_count: int
    max_generation_attempts: int
    rate_limiter: RateLimiter
    scenario_index: dict[tuple[str, str], int]

    async def prepare(
        self,
        spec: EndpointSpec,
        request: Request,
        values: dict[str, Any],
    ) -> tuple[BaseModel, int | None, set[str]]:
        self._check_rate_limit(spec)
        _check_bearer(spec, request)
        binding = spec._binding
        assert binding is not None
        data, supplied = binding.bind(values)
        if request.method in {"POST", "PUT", "PATCH", "DELETE"}:
            supplied.update(
                getattr(request.state, "_semblance_dependency_body_fields", ())
            )
            authorize_fields(request, supplied)
        try:
            if binding.inferred:
                assert data is not None
                merged = data
            else:
                merged = merge_path_input(
                    spec.input_model, data, dict(request.path_params)
                )
        except (HTTPException, ValidationError) as exc:
            if request_security(request) is not None:
                raise HTTPException(422, "Invalid request input") from None
            if isinstance(exc, ValidationError):
                raise HTTPException(422, _validation_error_detail(exc)) from None
            raise
        seed = self._resolve_seed(spec.seed_from, merged)
        _apply_error_map(spec, merged)
        self._apply_scenario(spec)
        _maybe_raise_error(spec.error_rate, spec.error_codes, seed)
        await _await_latency(spec.latency_ms, spec.jitter_ms)
        return merged, seed, supplied

    def generate(
        self,
        spec: EndpointSpec,
        request: Request,
        merged: BaseModel,
        seed: int | None,
    ) -> BaseModel | list[BaseModel]:
        output_annotation = spec.output_annotation
        assert output_annotation is not None
        if spec.page_table is not None:
            return _page_table_response(spec, request, merged, output_annotation)
        count = self._resolve_list_count(spec.list_count, merged)
        security = request_security(request)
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
                filter_by=spec.filter_by,
                request=request,
                max_generation_attempts=self.max_generation_attempts,
                item_visible=visibility,
            )
        except ListGenerationLimitError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    def _resolve_seed(
        self, seed_from: str | None, input_instance: BaseModel
    ) -> int | None:
        """Resolve seed from API default or input field."""
        if self.seed is not None:
            return self.seed
        if seed_from:
            val = input_instance.model_dump().get(seed_from)
            if val is not None:
                try:
                    return int(val)
                except (TypeError, ValueError, OverflowError):
                    pass
        return None

    def _resolve_list_count(
        self, list_count: int | str | None, input_instance: BaseModel
    ) -> int:
        """Resolve list_count to int; when str, use input field value."""
        if isinstance(list_count, int):
            return max(1, list_count)
        if list_count is None:
            return max(1, self.default_list_count)
        val = input_instance.model_dump().get(list_count, 5)
        try:
            n = int(val) if val is not None else 5
            return max(1, n)
        except (TypeError, ValueError, OverflowError):
            return 5

    def _check_rate_limit(self, spec: EndpointSpec) -> None:
        """Raise HTTPException 429 if rate limit exceeded."""
        if spec.rate_limit is None or spec.rate_limit <= 0:
            return
        method = spec.methods[0]
        if not self.rate_limiter.check_and_record(spec.path, method, spec.rate_limit):
            raise HTTPException(
                status_code=429, detail="Rate limit exceeded (simulated)"
            )

    def _apply_scenario(self, spec: EndpointSpec) -> None:
        if not spec.scenario:
            return
        key = (spec.methods[0], spec.path)
        idx = self.scenario_index.get(key, 0)
        step = spec.scenario[min(idx, len(spec.scenario) - 1)]
        self.scenario_index[key] = idx + 1
        if step.status != 200:
            detail = step.detail if step.detail is not None else "Simulated error"
            raise HTTPException(status_code=step.status, detail=detail)


def _validation_error_detail(exc: ValidationError) -> list[dict[str, Any]]:
    """Return JSON-safe Pydantic details, preserving exception context as text."""
    return cast(
        list[dict[str, Any]],
        jsonable_encoder(exc.errors(), custom_encoder={Exception: str}),
    )


def request_security(
    request: Request,
) -> tuple[SecurityRuntime, SecurityContext] | None:
    runtime = getattr(request.app.state, "security", None)
    context = getattr(request.state, "security_context", None)
    if isinstance(runtime, SecurityRuntime) and isinstance(context, SecurityContext):
        return runtime, context
    return None


def authorize_resource(request: Request, resource: BaseModel) -> None:
    security = request_security(request)
    if security is not None:
        runtime, context = security
        runtime.authorize(context, resource=resource)


def authorize_fields(
    request: Request,
    fields: set[str],
    current: BaseModel | None = None,
    replacement: BaseModel | None = None,
) -> None:
    security = request_security(request)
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


def _raise_stateful_not_found(
    request: Request,
    collection_path: str,
    id_field: str,
    id_value: object,
    *,
    verbose_errors: bool,
) -> NoReturn:
    security = request_security(request)
    if security is not None:
        runtime, context = security
        if context.policy is not None and context.policy.conceal:
            runtime.reject(context, 404, "resource_not_found")

    detail: str | dict[str, str] = "Not found"
    if verbose_errors:
        detail = {
            "detail": "Not found",
            "collection": collection_path,
            "id_field": id_field,
            "id_value": str(id_value),
        }
    raise HTTPException(status_code=404, detail=detail)


def read_item(
    store: StatefulStore,
    request: Request,
    item: ItemIdentity,
    required: bool,
    *,
    verbose_errors: bool,
    exclude: BaseModel | None = None,
) -> BaseModel | None:
    collection, field, value = item
    record = store.get_by_id(collection, value, field, exclude=exclude)
    if record is not None:
        authorize_resource(request, record)
    elif required:
        _raise_stateful_not_found(
            request, collection, field, value, verbose_errors=verbose_errors
        )
    return record


def stored_list(
    store: StatefulStore, spec: EndpointSpec, request: Request, merged: BaseModel
) -> list[BaseModel]:
    items = store.get_all(spec.path)
    if spec.filter_by:
        target = merged.model_dump().get(spec.filter_by)
        items = [
            item for item in items if getattr(item, spec.filter_by, None) == target
        ]
    security = request_security(request)
    if security is not None:
        runtime, context = security
        items = [item for item in items if runtime.visible(context, resource=item)]
    return items


def render_response(
    spec: EndpointSpec,
    request: Request,
    value: BaseModel | list[BaseModel],
    *,
    validate: bool,
    serialize: bool,
    check_public_id: Callable[[BaseModel, Any, Any], None] | None,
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


def _page_table_response(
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

    security = request_security(request)
    filtered = security is not None and _requires_resource(security[1].policy)

    def items_for(token: str | None) -> list[BaseModel]:
        items = [
            model.model_validate(item) if isinstance(item, dict) else item
            for item in table.pages[token]
        ]
        if security is not None:
            runtime, context = security
            return [item for item in items if runtime.visible(context, resource=item)]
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


def _check_bearer(spec: EndpointSpec, request: Request) -> None:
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
        raise HTTPException(status_code=401, detail="Unauthorized", headers=challenge)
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
        raise HTTPException(status_code=401, detail="Unauthorized", headers=challenge)


def _apply_error_map(spec: EndpointSpec, merged: BaseModel) -> None:
    if not spec.errors:
        return
    for case in spec.errors:
        if case.when(merged):
            raise HTTPException(status_code=case.status, detail=case.detail)


async def _await_latency(latency_ms: float, jitter_ms: float) -> None:
    """Await latency simulation. Call from async handler."""
    if latency_ms <= 0 and jitter_ms <= 0:
        return
    base_s = latency_ms / 1000
    jitter_s = random.uniform(-jitter_ms, jitter_ms) / 1000
    duration = max(0, base_s + jitter_s)
    if duration > 0:
        await asyncio.sleep(duration)


def _maybe_raise_error(
    error_rate: float, error_codes: list[int], seed: int | None
) -> None:
    """With probability error_rate, raise HTTPException."""
    if error_rate <= 0:
        return
    rng = random.Random(seed) if seed is not None else random
    if rng.random() < error_rate:
        code = rng.choice(error_codes)
        raise HTTPException(status_code=code, detail="Simulated error")
