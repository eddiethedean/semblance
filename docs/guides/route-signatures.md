# Declare routes with function signatures

Semblance 0.13 uses FastAPI to validate request parameters and Pydantic to
describe generated responses. Semblance uses the function signature and
generates the response without calling the declaration's body.

Install `semblance==0.13.0` with [Python 3.11 or newer](installation.md).
Save this example as **`orders.py`**.

```python
from typing import Annotated

from fastapi import Query
from pydantic import BaseModel
from semblance import SemblanceAPI


class Order(BaseModel):
    order_id: int
    status: str


api = SemblanceAPI()


@api.get("/orders", list_count="limit")
def orders(limit: Annotated[int, Query(ge=1, le=50)] = 10) -> list[Order]:
    raise NotImplementedError


app = api.as_fastapi()
```

Start the server with `semblance run orders:api --port 8000`.
`GET /orders?limit=3` returns three generated orders. OpenAPI lists the query
parameter's limits and default. Keep this file for the
[signature-based property test](testing.md#test-a-signature-based-endpoint).

## Requests and responses

Declare path fields by their template names. Use `Query()` for a grouped
Pydantic query model or for scalar query constraints and aliases. A route with
no request fields can use an empty signature. In this example, `OrderInput`
is a Pydantic model and the wire body is `{"item": {"sku": "widget-01"}}`.

```python
from fastapi import Body, Path


class OrderInput(BaseModel):
    sku: str


@api.post("/orders", status_code=201)
def create_order(item: Annotated[OrderInput, Body(embed=True)]) -> Order:
    raise NotImplementedError


@api.delete("/orders/{order_id}", status_code=204)
def delete_order(order_id: Annotated[int, Path(gt=0)]) -> None:
    raise NotImplementedError
```

Insert these declarations before `app = api.as_fastapi()` when using both
examples in one file. POST returns 201 with an order. DELETE returns 204
with an empty response and accepts a request without a body. If you declare
a body model on an inferred DELETE, give it a default of `None` to make it
optional, for example `payload: OrderInput | None = None`.

Use the return annotation for the generated model or set
`response_model=Order` to override it. Paths and request models contribute
validated Python field names to `FromInput`, `list_count`, and other simulation
options. For example, `FromInput("order_id")` uses the integer validated from
`/orders/0042`. Dependency-only inputs and dependency return values stay in
FastAPI's dependency graph.

## Guards, OAuth, and operation policies

Add reusable guards with `dependencies=[Depends(require_sandbox)]`. To receive
a dependency value in a native FastAPI route, use a parameter with
`Annotated[T, Depends(fn)]` or a `Depends(fn)` default. A Semblance
declaration accepts both forms and can reuse the same alias. Set test overrides
on the FastAPI app that serves the route. When mounting with
`child = api.mount_into(parent, "/simulation")`, use
`child.dependency_overrides`. Use the original dependency callable as the
key and the replacement callable as the value.

### Scoped OAuth

Import `require_oauth` from `semblance.security`. Create the OAuth router with `create_oauth_router(issuer)` and use
`require_oauth(oauth_router)` with `Security(..., scopes=["orders:read"])`.
Include the router on the app that serves the protected routes. For custom
endpoints, pass `paths=` and `prefix=` to the router factory. When the app is
mounted, use the token URL advertised by that mount's OpenAPI document.
A missing or invalid access token returns 401. A valid token without the
required scope returns 403. Use this standalone guard on operations without
`oauth=`, static bearer tokens, or a matching security profile policy.

The example app includes a scoped simulator route, a native route that
receives a verified `Principal`, and a client that obtains a token before
calling the simulator. The example modules live in the source checkout.
With your virtual environment active, get the matching examples and install
the optional client dependency.

```sh
git clone --branch v0.13.0 https://github.com/eddiethedean/semblance.git
cd semblance
python -m pip install "semblance==0.13.0" "httpx2>=2.13"
```

From the repository root, start the app in one terminal.

```sh
semblance run examples.route_signatures.app:app --port 8000
```

From the same directory in a second terminal, run
`python -m examples.route_signatures.client`. It prints an order with
`order_id: 42` and a generated `status`. To exercise the same flow with curl,
copy the `access_token` from the first response into the second command.

```sh
curl -sS -u orders-client:local-secret \
  -d 'grant_type=client_credentials&scope=orders:read' \
  http://127.0.0.1:8000/oauth/token
```

```sh
curl -sS -H "Authorization: Bearer <access_token>" \
  http://127.0.0.1:8000/orders/42/status
```

### Operation policies

For resource access, tenant checks, quotas, and response projection, use
`Depends(profile.require("GET /orders/{order_id}/status"))` with the same
`SecurityProfile` passed to `SemblanceAPI`. The operation key uses the declared
path template, including any Starlette converter. On native routes, set
`app.state.security_runtime = SecurityRuntime(profile)` and register routes on
`APIRouter(route_class=SecurityRoute)`. Install an exception handler for
`SecurityError` that preserves the status and headers. The example also
configures `runtime.openapi_security()` and wraps the app with profile
middleware for request limits and CORS. Authorize the loaded resource with
`authorize_resource(request, resource)` and return the result from
`project_resource(request, resource.model_dump())` when the policy projects
the response. These calls reuse the context from the operation check.

The policy example exposes both implementations. Choose either app when
starting the server and send `X-Order-Key: fixture-reader` to
`GET /orders/42/status`.

```sh
semblance run examples.route_signatures.policy_app:simulated_app
semblance run examples.route_signatures.policy_app:native_app
```

```sh
curl -sS -H 'X-Order-Key: fixture-reader' http://127.0.0.1:8000/orders/42/status
```

Both apps return 200 with `order_id` and `status`. The policy omits
`internal_notes`. The native example returns `"ready"` as its status.
See the [native policy API](../api/security.md#native-fastapi-policy-hooks)
for the runtime hooks.

## Migrate an explicit declaration

Existing `input=` and `output=` declarations are supported. To migrate, move
path fields into the function signature, use an annotated `Query()` model or
a JSON model for remaining input, and declare the generated model as the
return type. An existing DELETE with explicit `input=` and omitted output
keeps its empty `204` response. Use `status_code=204` and `-> None` on new
signature-based DELETE declarations.

For a stateful item write, use a single trailing path parameter and the same
Python field name on the persisted model. A serialization alias can expose
a different name on the wire. For example, a model field `order_id` with
`Field(serialization_alias="id")` is valid for `/orders/{order_id:int}`.
A new collection POST uses the identity field of its item routes. See
[stateful identities](stateful-mode.md#ids-and-collection-paths) for validation and conflict behavior.

Run `semblance validate module:api` after migrating. If registration rejects
a bare GET model, annotate it with `Query()`. If a forward reference cannot
be resolved, make the annotation or dependency alias available at module scope.
See the [API reference](../api/index.md#register-a-route) for supported decorator options.
