"""Static consumer checks for typing information shipped in package wheels."""

import random
from typing import Annotated, Any, assert_type

from fastapi import APIRouter, FastAPI, Query, Response, Security
from pydantic import BaseModel

from semblance import (
    LinkProtocol,
    PageSlice,
    PaginatedResponse,
    SemblanceAPI,
    register_link,
)
from semblance.api import EndpointSpec
from semblance.oauth import (
    AuthenticatedClient,
    ClientRegistration,
    OAuthEngine,
    OAuthError,
    OAuthPolicy,
    TokenSet,
)
from semblance.oauth_http import (
    OAuthConsentRequest,
    OAuthDiscoveryConfig,
    OAuthResponseFormatter,
    create_oauth_router,
)
from semblance.security import Principal, require_oauth
from semblance_databricks import DatabricksMock
from semblance_foundry import FoundryMock


class CustomAPI(SemblanceAPI):
    pass


class CustomFoundryMock(FoundryMock):
    pass


class CustomDatabricksMock(DatabricksMock):
    pass


assert_type(CustomAPI.from_config(), CustomAPI)
assert_type(CustomFoundryMock().load_fixture("fixture.yaml"), CustomFoundryMock)
assert_type(CustomFoundryMock().load_bundled_fixture(), CustomFoundryMock)
assert_type(CustomDatabricksMock().load_fixture("fixture.yaml"), CustomDatabricksMock)
assert_type(CustomDatabricksMock().load_bundled_fixture(), CustomDatabricksMock)
assert_type(PageSlice[int](items=[1]).items, list[int])
assert_type(
    PaginatedResponse[str](items=["item"], total=1, limit=10, offset=0).items,
    list[str],
)
issuer = OAuthEngine(
    (ClientRegistration("local-client", "example-secret"),), OAuthPolicy(60, 30, 300, 5)
)
assert_type(issuer.authenticate("local-client", "example-secret"), AuthenticatedClient)
assert_type(issuer.scopes_supported, tuple[str, ...])
token_formatter = OAuthResponseFormatter[TokenSet](
    lambda token: {"access_token": token.access_token}, {"type": "object"}
)
error_formatter = OAuthResponseFormatter[OAuthError](
    lambda error: {"error": error.error}, {"type": "object"}
)
discovery = OAuthDiscoveryConfig(paths=("/.well-known/local-oauth",))
assert_type(discovery, OAuthDiscoveryConfig)
assert_type(
    OAuthConsentRequest("client", ("read",), "transaction", "/consent"),
    OAuthConsentRequest,
)
assert_type(
    create_oauth_router(
        issuer,
        discovery=discovery,
        consent_page=lambda prompt: Response(content=prompt.transaction_id),
        token_response_formatter=token_formatter,
        error_response_formatter=error_formatter,
    ),
    APIRouter,
)


class CustomLink:
    def resolve(self, input_data: dict[str, Any], rng: random.Random) -> object | None:
        return input_data.get("value")


link_type: type[LinkProtocol] = CustomLink
register_link(link_type)


route_api = SemblanceAPI()
order_access = require_oauth(create_oauth_router(issuer))
OrderReader = Annotated[Principal, Security(order_access, scopes=["orders:read"])]


class Order(BaseModel):
    quantity: int


@route_api.get("/orders")
def orders(
    principal: OrderReader, limit: Annotated[int, Query(gt=0)] = 1
) -> list[Order]:
    assert_type(principal, Principal)
    return [Order(quantity=limit)]


assert_type(orders(Principal("fixture")), list[Order])
assert_type(route_api.get_spec("/orders", "GET"), EndpointSpec | None)
assert_type(route_api.get_endpoint_specs(), list[EndpointSpec])
assert_type(route_api.mount_into(FastAPI(), "/simulation"), FastAPI)
