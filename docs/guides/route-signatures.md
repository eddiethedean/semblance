# Declare routes with function signatures

Semblance 0.13 uses FastAPI to validate request parameters and Pydantic to
describe generated responses. Semblance uses the function signature and
generates the response without calling the declaration's body.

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

`GET /orders?limit=3` returns three generated orders. OpenAPI lists the query
parameter's limits and default.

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

Register all declarations before calling `api.as_fastapi()`. For inferred
DELETE routes, an annotated body is required unless its declaration permits
omission. Use `payload: OrderInput | None = None` for an optional JSON body.

Use the return annotation for the generated model or set
`response_model=Order` to override it. Paths and request models contribute
validated Python field names to `FromInput`, `list_count`, and other simulation
options. For example, `FromInput("order_id")` uses the integer validated from
`/orders/0042`. Dependency-only inputs and dependency return values stay in
FastAPI's dependency graph.

## Binary and streaming routes

Use `api.native_route` to register a handler that runs through FastAPI alongside
generated routes. Declare the upload media type with `Body` and use the same
download media type in the response contract and the handler.

```python
from typing import Annotated

from fastapi import Body, HTTPException
from fastapi.responses import Response, StreamingResponse
from semblance import SemblanceAPI

api = SemblanceAPI()
binary_type = "application/octet-stream"
files: dict[str, bytes] = {}


@api.native_route("/files/{name}", methods=["POST"], status_code=204)
def upload(name: str, content: Annotated[bytes, Body(media_type=binary_type)]) -> Response:
    files[name] = content
    return Response(status_code=204)


@api.native_route(
    "/files/{name}",
    methods=["GET"],
    response_class=StreamingResponse,
    responses={200: {"content": {binary_type: {"schema": {"type": "string", "format": "binary"}}}}},
)
def download(name: str) -> StreamingResponse:
    if name not in files:
        raise HTTPException(status_code=404)
    content = files[name]
    chunks = (content[i : i + 65536] for i in range(0, len(content), 65536))
    return StreamingResponse(chunks, media_type=binary_type)


app = api.as_fastapi()
```

Native routes accept FastAPI route options and dependencies. Each method gets
its own OpenAPI operation. Set `operation_id` on a single-method declaration
to supply a custom ID. The handler owns
storage and response generation. Security profiles can apply operation-level
grants to native routes. Resource policies, write-field restrictions, and
response projections in a security profile are supported on generated routes.
For native routes, implement domain-specific checks in the handler or its
dependencies. OpenAPI includes native routes, and JSON sample exporters skip them.

## Guards, OAuth, and operation policies

Add reusable guards with `dependencies=[Depends(require_sandbox)]`. To receive
a dependency value in a native FastAPI route, use a parameter with
`Annotated[T, Depends(fn)]` or a `Depends(fn)` default. A Semblance
declaration accepts both forms and can reuse the same alias. Set test overrides
on the FastAPI app that serves the route. When mounting with
`child = api.mount_into(parent, "/simulation")`, use
`child.dependency_overrides`.

Create the OAuth router with `create_oauth_router(issuer)` and use
`require_oauth(oauth_router)` with `Security(..., scopes=["orders:read"])`.
Include the router on the app that serves the protected routes. For custom
endpoints, pass `paths=` and `prefix=` to the router factory. When the app is
mounted, use the token URL advertised by that mount's OpenAPI document.

The example app includes a scoped simulator route, a native route that
receives a verified `Principal`, and a client that obtains a token before
calling the simulator. Run these commands from the repository root in separate
terminal sessions.

```sh
semblance run examples.route_signatures.app:app
python -m examples.route_signatures.client
```

For resource access, tenant checks, quotas, and response projection, use
`Depends(profile.require("GET /orders/{order_id}/status"))` with the same
`SecurityProfile` passed to `SemblanceAPI`. The operation key uses the declared
path template, including any Starlette converter. Native routes use
`SecurityRoute` with that profile's runtime. Authorize the loaded resource with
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
A new collection POST uses the identity field of its item routes.

Run `semblance validate module:api` after migrating. If registration rejects
a bare GET model, annotate it with `Query()`. If a forward reference cannot
be resolved, make the annotation or dependency alias available at module scope.
The [phase plan](../route_signature_plan.md) lists compatibility cases.
