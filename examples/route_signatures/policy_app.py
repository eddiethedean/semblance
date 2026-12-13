"""The same operation policy on a simulated route and a native FastAPI route."""

from typing import Annotated
from uuid import uuid4

from fastapi import APIRouter, Depends, FastAPI, Path, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from semblance import FromInput, SemblanceAPI
from semblance.security import (
    CredentialScheme,
    FixtureCredential,
    Principal,
    ResponseProjection,
    SecurityError,
    SecurityPolicy,
    SecurityProfile,
    SecurityRuntime,
)
from semblance.security_adapter import (
    SecurityRoute,
    authorize_resource,
    project_resource,
)
from semblance.security_controls import (
    ControlDeniedError,
    Controls,
    Cors,
    RequestLimits,
)


class OrderRecord(BaseModel):
    order_id: Annotated[int, FromInput("order_id")]
    status: str
    internal_notes: str


class PublicOrderStatus(BaseModel):
    order_id: int
    status: str


ORDER_PATH = "/orders/{order_id}/status"
OPERATION = f"GET {ORDER_PATH}"
profile = SecurityProfile(
    principals={"reader": Principal("reader")},
    schemes={
        "key": CredentialScheme(
            "api_key",
            name="X-Order-Key",
            credentials=(FixtureCredential("reader-key", "reader", "fixture-reader"),),
        )
    },
    operations={
        OPERATION: SecurityPolicy(
            requirements=(("key",),),
            resource_check=lambda context, record: record.order_id == 42,
            response_projections=(ResponseProjection(PublicOrderStatus),),
        ),
    },
    controls=Controls(
        limits=RequestLimits(body_bytes=1024),
        cors=Cors(origins=("https://client.example",), methods=("GET",)),
    ),
)
read_order = profile.require(OPERATION)


api = SemblanceAPI(security_profile=profile, seed=42)


@api.get(ORDER_PATH, dependencies=[Depends(read_order)])
def simulated_order(order_id: Annotated[int, Path(gt=0)]) -> OrderRecord:
    raise NotImplementedError


simulated_app = api.as_fastapi()
native_app = FastAPI()
runtime = SecurityRuntime(profile)
native_app.state.security_runtime = runtime
router = APIRouter(route_class=SecurityRoute)


@native_app.exception_handler(SecurityError)
async def security_error(request: Request, exc: SecurityError) -> JSONResponse:
    return JSONResponse(
        {"detail": exc.detail}, status_code=exc.status_code, headers=exc.headers
    )


def control_error(request: Request, exc: ControlDeniedError) -> JSONResponse:
    request_id = uuid4().hex
    runtime.control_error(request, exc, request_id)
    failure = SecurityError(exc.status, exc.reason, exc.headers)
    return JSONResponse(
        {"detail": failure.detail},
        status_code=failure.status_code,
        headers={**failure.headers, "X-Request-ID": request_id},
    )


@router.get(
    ORDER_PATH, dependencies=[Depends(read_order)], response_model=PublicOrderStatus
)
def native_order(request: Request, order_id: Annotated[int, Path(gt=0)]) -> dict:
    record = OrderRecord(order_id=order_id, status="ready", internal_notes="fixture")
    authorize_resource(request, record)
    return project_resource(request, record.model_dump())


native_app.include_router(router)
runtime.openapi_security(
    native_app, applies_to=lambda method, path: f"{method} {path}" == OPERATION
)
if runtime.controls is not None:
    runtime.controls.wrap(native_app, formatter=control_error)
