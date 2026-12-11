"""Simulated routes using typed input, response, and security declarations."""

from typing import Annotated, Literal

from fastapi import Body, Depends, Header, HTTPException, Path, Query, Security
from pydantic import BaseModel

from semblance import FromInput, SemblanceAPI
from semblance.oauth import ClientRegistration, OAuthEngine, OAuthPolicy
from semblance.oauth_http import create_oauth_router
from semblance.security import Principal, require_oauth


class Order(BaseModel):
    order_id: int
    status: str


class OrderStatus(Order):
    order_id: Annotated[int, FromInput("order_id")]


class CreateOrder(BaseModel):
    sku: str


class ServiceStatus(BaseModel):
    status: Literal["ready"] = "ready"


class Lookup(BaseModel):
    id: Annotated[int, FromInput("id")]


class OrderQuery(BaseModel):
    include_history: bool = False


issuer = OAuthEngine(
    clients=(
        ClientRegistration("orders-client", "local-secret", scopes=("orders:read",)),
    ),
    policy=OAuthPolicy(
        access_token_ttl=300, code_ttl=120, refresh_idle_ttl=3600, refresh_grace=30
    ),
)
oauth_router = create_oauth_router(issuer)
read_orders = require_oauth(oauth_router)
OrderReader = Annotated[Principal, Security(read_orders, scopes=["orders:read"])]

api = SemblanceAPI(seed=42)


@api.get("/orders", list_count="limit")
def orders(limit: Annotated[int, Query(ge=1, le=50)] = 10) -> list[Order]:
    raise NotImplementedError


@api.get("/ready")
def ready() -> ServiceStatus:
    raise NotImplementedError


@api.post("/orders", status_code=201)
def create_order(item: Annotated[CreateOrder, Body(embed=True)]) -> Order:
    raise NotImplementedError


@api.post("/orders/{order_id}/items", status_code=202)
def add_item(
    order_id: Annotated[int, Path(gt=0)],
    notify: Annotated[bool, Query()],
    item: Annotated[CreateOrder, Body(embed=True)],
) -> OrderStatus:
    raise NotImplementedError


@api.delete("/orders/{order_id}", status_code=204)
def delete_order(order_id: Annotated[int, Path(gt=0)]) -> None:
    raise NotImplementedError


@api.get("/orders/{order_id}/preview", response_model=OrderStatus)
def preview(order_id: Annotated[int, Path(gt=0)]) -> Order:
    raise NotImplementedError


def require_sandbox(tenant: Annotated[str, Header(alias="X-Tenant")]) -> None:
    if tenant != "sandbox":
        raise HTTPException(status_code=403, detail="Sandbox tenant required")


@api.get("/sandbox/status", dependencies=[Depends(require_sandbox)])
def sandbox_status() -> ServiceStatus:
    raise NotImplementedError


@api.get("/lookup/{id:int}")
def lookup(id: int) -> Lookup:
    raise NotImplementedError


@api.get(
    "/orders/{order_id}/status",
    dependencies=[Security(read_orders, scopes=["orders:read"])],
)
def order_status(
    order_id: Annotated[int, Path(gt=0)],
    query: Annotated[OrderQuery, Query()],
) -> OrderStatus:
    raise NotImplementedError


app = api.as_fastapi()
app.include_router(oauth_router)


@app.get("/me")
def current_reader(principal: OrderReader) -> dict[str, str]:
    return {"subject": principal.subject}
