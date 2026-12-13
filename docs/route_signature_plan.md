# Phase 0.13 — Route models and security from function signatures

Historical design proposal for Semblance 0.13.0. See the
[route signatures guide](guides/route-signatures.md) for the released API.

Declare the HTTP inputs and response shape in a function signature. FastAPI
validates `limit` and includes its bounds and default in OpenAPI. Semblance uses
the validated value for `list_count`, so `GET /orders?limit=3` returns three
generated orders. **Semblance never calls the declaration's function body.**
See the [route signatures guide](guides/route-signatures.md) for runnable examples.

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

Use a return annotation for the usual response declaration and `response_model=`
when you need an explicit override. Group query fields with `Query()`. Use
decorator dependencies for guards and parameter dependencies when a consumer
needs the resolved value. See the [migration rules](#existing-declarations)
for routes that already use explicit models.

## Public contract

| Registration | Request | Response |
|---|---|---|
| GET, POST, PUT, PATCH | Use explicit `input=` when supplied. Otherwise infer request parameters from the signature. | Use explicit `output=` or `response_model=` when supplied. Otherwise infer from the return annotation. |
| DELETE with explicit `input=` | Use the supplied model. | Stateful deletion by ID returns `204`. Other DELETE routes use explicit `output=` or `response_model=` when supplied and return `204` on omission, regardless of the placeholder's return annotation. |
| DELETE with inferred input | Infer request parameters from the signature. | Use an explicit response model when supplied. Otherwise infer from the return annotation. Declare `status_code=204` with `-> None` for an empty response. |

### Request parameters and models

- Infer typed path parameters by name from the route template. Respect
  `Annotated[int, Path(gt=0)]` and other FastAPI path constraints. Reject
  `Path(alias=...)` when the alias differs from the template name. On inferred
  routes, use each validated path value for `FromInput`, resource authorization,
  and stateful reads, writes, and deletes. For example, `/orders/0042` resolves
  to the same integer ID as `/orders/42`. Use Starlette's parsed template to
  identify parameters and derive collection keys for stateful item routes.
  For `/orders/{id:int}`, use the parameter `id` and collection key `/orders`.
  Use the declared template, including its converter, for operation-policy
  lookup. Existing explicit input models keep their path handling. For scalar
  query parameters, support FastAPI's name-based inference, `Query()` metadata,
  optional annotations such as `str | None`, and ordinary defaults.
- Declare a grouped query model with `Annotated[OrderQuery, Query()]`.
  A bare Pydantic model on GET raises a registration error that points to
  `Query()`. Support one Pydantic JSON body, with a bare annotation or `Body()`
  on POST, PUT, PATCH, and DELETE. Honor `Body(embed=True)` so both the runtime
  and OpenAPI use the named JSON envelope. On an inferred DELETE, a body
  parameter without a default is required. Use `payload: DeleteOptions | None = None`
  for an optional body, or `payload: Annotated[DeleteOptions | None, Body(embed=True)] = None`
  for an optional body wrapped under `payload` when supplied. OpenAPI reflects
  requiredness and the envelope. A DELETE with no body parameter anywhere in
  its dependency graph has no `requestBody` in OpenAPI. DELETE with explicit
  `input=` keeps its optional body behavior. A route with no request fields
  needs no empty input model.
- Count body declarations across the generated handler and its full FastAPI
  dependency graph at registration. A dependency can bind the sole body.
  Reject a second distinct body parameter, including one on a nested
  dependency, and identify both declarations in the error. Count a shared
  dependency's body declaration once when multiple branches reference it.
- Support a single query model or individual scalar query parameters on a
  route. Keep native binding for request parameters declared by dependencies.
  On generated routes, retain FastAPI 0.115.0 support by correcting OpenAPI
  when FastAPI emits a grouped query model as one parameter alongside a
  dependency's query parameters. On the minimum version, also restore the
  wire alias before model validation so an aliased value binds even when the
  model accepts only aliases. Publish the model fields and dependency
  parameters individually, with their aliases, required flags, constraints,
  and defaults. Reuse the native schema when it already has that shape.
  Reject a query model with `extra="forbid"` alongside dependencies that
  declare query parameters. FastAPI passes those parameters to the model as
  extra fields. The registration error should point to scalar query parameters
  or a model that accepts extra fields.
- Let FastAPI and Pydantic apply aliases, bounds, lengths, and validation
  defaults. Preserve the wire aliases in OpenAPI. Use validated Python field
  and parameter names for `FromInput`, resource authorization, and simulation
  options. An embedded body supplies the same model fields after validation.
  Preserve path-field precedence for existing explicit models. Reject duplicate
  fields across inferred sources when they would make a link or policy reference
  ambiguous, and reject conflicting request markers with an explicit `input=`.
- Capture the validated body's `model_fields_set` before merging request
  values. Keep those supplied Python field names as separate request metadata
  for field-level write authorization. Embedded bodies and wire aliases use
  the same rule. An omitted body contributes an empty set. Explicit values
  count as supplied even when they equal their defaults. Keep the existing
  PUT and PATCH check for protected fields changed by the generated replacement.
- Support runtime annotations and module-level names that resolve at
  registration, including `Annotated` aliases, postponed annotations, and
  quoted references. Reject unsupported signatures and binding options with a
  registration error. Keep multiple JSON body models and grouped header and
  cookie models for a later phase.

### Response models and status codes

- `response_model=Order` explicitly selects the model Semblance uses to
  generate the response. `response_model=` and `output=` each take precedence
  over the return annotation. Passing both is a registration error.
- Support the output shapes already available to the method, including a model,
  `list[Model]`, `PaginatedResponse[Model]`, and `PageSlice[Model]` where applicable.
  Preserve public response-model filtering and options such as `page_table`.
  Pydantic field metadata such as `Annotated[int, FromInput("order_id")]`
  continues to work inside the model.
- `status_code=` selects a success status in HTTP and OpenAPI, including on
  projected responses. Support body-bearing `2xx` statuses such as `201` and
  `202`. Use `204` for empty successes. The status override rejects `205`,
  which also requires an empty response. For an inferred empty response,
  declare `status_code=204` with
  `-> None`. Reject `-> None` without `204` on routes that infer output and
  reject a model with an explicit `status_code=204`. Reject `response_model=None`
  with an error that points to the empty-response declaration. FastAPI uses
  that spelling to
  [disable response-model processing](https://fastapi.tiangolo.com/tutorial/response-model/#disable-response-model).
- Stateful POST, PUT, and PATCH persist a single generated record. Require
  a single record model at registration. Reject bodyless responses. The
  legacy `output=` rule below covers existing lists and pagination envelopes.
  Stateless writes can use the response shapes their method supports.
- For stateful writes that persist a record, prepare the complete record,
  including any generated ID, before building the success response. Validate,
  project when configured, and serialize the response before committing the
  record. Persist the full record used to build the response. If response
  construction fails, return the applicable error and leave stored state intact.
- New stateful PUT and PATCH declarations require an item path with a single
  trailing ID parameter. Apply the same identity rule to a stateful POST
  on an item path. Use the template parameter's name as the persisted model's
  Python field name. For `/orders/{order_id}`, declare `order_id` on the
  generation model. A serialization alias can expose it as `id` on the wire.
  Reject unsupported paths and missing identity fields at registration.
  Bind the validated path ID to that field and check that it matches the
  requested ID under the store's lookup rule before mutating state. GET
  and DELETE use the same field and collection key for that item path.
- A new stateful collection POST uses the same identity field as its item
  routes. Once all routes have been declared, use their parsed collection
  paths to associate an item route such as `/orders/{order_id:int}` with
  `POST /orders`. Require `order_id` on the persisted model. `as_fastapi()`
  and `semblance validate` report conflicting item ID names or a missing
  field on the POST model, identifying the affected routes. A collection
  without item routes can still store collection-only records. Before
  committing an item-backed record, check that its generated ID matches the
  lookup value produced by the registered item GET's path binding, when an
  item GET exists. With an ID field exposed in the POST response, a client
  can use that ID to retrieve the record through the item route. A new POST
  to an item-backed collection returns `409` when the ID already exists.
- Successful stateful deletion by ID uses `204` with an empty body in HTTP
  and OpenAPI. Reject a body-bearing response declaration for new stateful
  deletion routes, subject to the legacy `output=` rule below.

An empty response declares its HTTP status and return type together.

```python
@api.delete("/orders/{order_id}", status_code=204)
def delete_order(order_id: int) -> None:
    raise NotImplementedError
```

### Existing declarations

Existing `input=` and `output=` declarations remain valid. Migrate a GET input
model to a `Query()` parameter and a JSON input model to a body parameter. Move
path fields out of the input model and declare each on the function by its
template name. Use the existing model as the return annotation or pass it as
`response_model=`. A DELETE with explicit `input=` still returns `204` when its
output is omitted or `output=None` is supplied. A new signature-based DELETE
with an empty response declares `status_code=204` and `-> None`.

Preserve collection response behavior for existing stateful POST, PUT, and
PATCH declarations that specify both `input=` and `output=` and omit
`status_code=`. In particular, a legacy stateful POST with `output=list[Model]`
still generates a list without saving its items. Reject lists and pagination
envelopes on stateful writes using signature inference, `response_model=`, or
`status_code=`. Those writes also follow the stateful identity rules above.

Keep accepting an existing stateful DELETE by ID that passes `input=Model`
and `output=Model` without a status override. The output model has no role
in deletion. Document its existing empty `204` response in OpenAPI and omit
the previously advertised `200` schema. A stateless DELETE can still use its
output model to generate a body.

## FastAPI dependencies

A route can reuse an application guard with `dependencies=[Depends(...)]`.
In this example, the guard adds `X-Tenant` to the route's OpenAPI contract
and returns `403` for a tenant other than `sandbox`.

```python
from fastapi import Depends, Header, HTTPException


def require_sandbox(tenant: Annotated[str, Header(alias="X-Tenant")]) -> None:
    if tenant != "sandbox":
        raise HTTPException(status_code=403, detail="Sandbox tenant required")


@api.get("/sandbox/status", dependencies=[Depends(require_sandbox)])
def sandbox_status() -> ServiceStatus:
    raise NotImplementedError
```

- Support `Annotated[T, Depends(fn)]`, `value: T = Depends(fn)`, and
  `dependencies=[Depends(fn)]` on generated routes with either inferred or
  explicit models. Decorator dependencies are the usual form for guards.
  Parameter dependencies let the same declaration carry typed policy context.
  Accept composable sync and async callables and reusable `Annotated` aliases.
- Let FastAPI resolve sub-dependencies, request parameters declared by a
  dependency, per-request caching and `use_cache=False`, `HTTPException`,
  and `app.dependency_overrides` for testing. Include the dependency's public
  request requirements in OpenAPI. The declaration's function body stays a
  placeholder. Dependency results are separate from request fields and may
  supply policy context without being serialized or becoming `FromInput` fields.
- The FastAPI app serving the generated route owns its dependency overrides.
  `as_fastapi()` returns that app directly. Extend `mount_into()` to return the
  child FastAPI app it mounts, so callers can set `child.dependency_overrides`
  and send test requests through the parent. FastAPI resolves the child's
  dependencies from the child's mapping independently of the parent's overrides.
- A dependency may run before a sibling parameter has been validated. A guard
  that needs a validated resource identifier declares that input through
  FastAPI's dependency graph, or uses the validated resource context provided
  by Semblance's policy pipeline. Generated handlers enforce policy before any
  protected read, write, or response generation. Ordinary dependency overrides
  use FastAPI's behavior and leave the configured Semblance policy in force.
- Test the minimum supported FastAPI version in a dedicated CI job with
  compatible test dependencies. The development extra requires a newer version.
  Keep `as_router()`, class shorthand `Depends()`, and advanced dependency
  lifecycles as follow-up work. See FastAPI's
  [dependencies guide](https://fastapi.tiangolo.com/tutorial/dependencies/),
  [decorator guards](https://fastapi.tiangolo.com/tutorial/dependencies/dependencies-in-path-operation-decorators/),
  and [test overrides](https://fastapi.tiangolo.com/advanced/testing-dependencies/).

## Security annotations

### Require an OAuth scope

Use the issuer from the [OAuth guide](guides/oauth.md) to create the token
router. Pass that router to `require_oauth()` and include it on the app. The
simulated route declares the scope as a guard. `FromInput` uses the validated
path parameter to populate `order_id` in the generated response.

```python
from fastapi import Path, Security
from semblance import FromInput
from semblance.oauth_http import create_oauth_router
from semblance.security import require_oauth


class OrderQuery(BaseModel):
    include_history: bool = False


class OrderStatus(BaseModel):
    order_id: Annotated[int, FromInput("order_id")]
    status: str


oauth_router = create_oauth_router(issuer)
order_access = require_oauth(oauth_router)


@api.get(
    "/orders/{order_id}/status",
    dependencies=[Security(order_access, scopes=["orders:read"])],
)
def order_status(
    order_id: Annotated[int, Path(gt=0)],
    query: Annotated[OrderQuery, Query()],
) -> OrderStatus:
    raise NotImplementedError


app = api.as_fastapi()
app.include_router(oauth_router)
```

If the example lives in `orders.py`, serve the configured instance with
`semblance run orders:app`. The `orders:api` target constructs a fresh FastAPI
instance, so use `orders:app` for CLI exports that need the OAuth routes too.
To mount the configured instance, pass it to the parent app directly.

```python
from fastapi import FastAPI

parent = FastAPI()
parent.mount("/simulation", app)
```

When using `mount_into()` to create the child, include the OAuth router on
that returned child before serving requests or generating OpenAPI.

```python
parent = FastAPI()
child = api.mount_into(parent, "/simulation")
child.include_router(oauth_router)
```

Use the parameter form on a native FastAPI handler that reads the verified
principal. `Depends(order_access)` requires a live token. `Security()` also
requires the listed scopes. A token issued for client credentials identifies a
client principal. See FastAPI's [current user pattern](https://fastapi.tiangolo.com/tutorial/security/get-current-user/)
and [OAuth scopes](https://fastapi.tiangolo.com/advanced/security/oauth2-scopes/).

```python
from semblance.security import Principal

OrderReader = Annotated[Principal, Security(order_access, scopes=["orders:read"])]


@app.get("/orders/me")
def order_reader(principal: OrderReader) -> dict[str, str]:
    return {"subject": principal.subject}
```

For custom URLs, set endpoint paths with `OAuthPaths` and set a router prefix
once on `create_oauth_router(prefix=...)`. Include the router directly on the
app serving the protected routes. `require_oauth(router)` derives the issuer,
effective paths, and enabled endpoints from the router. Publish OAuth token
and authorization URLs as origin-relative paths with the effective ASGI
`root_path` included once. For an app mounted at `/simulation` with a router
prefix of `/auth` and `OAuthPaths(token="/token")`, publish the token URL
`/simulation/auth/token`. Keep the generated OpenAPI server URL at
`/simulation` so appending a resource path such as `/orders` yields
`/simulation/orders`. [OpenAPI path construction](https://spec.openapis.org/oas/v3.1.1.html#paths-object)

Render the URLs for the effective mount of the OpenAPI request. When callers
invoke `app.openapi()` directly, use the app's configured `root_path`, with
an empty prefix for an unmounted app. Use the effective prefix when caching
rendered documents so each mount gets its own OAuth URLs. Advertise a flow
only when the issuer enables its grant and the router exposes the required
endpoints. For example, `include_authorize=False` omits authorization code
from OpenAPI even when the issuer enables that grant.

### Enforce an operation policy

Use a [0.12 security profile](api_security_simulation_plan.md) when the route
needs resource or tenant checks, response projection, or audit. Pass the same
`METHOD /path-template` key used by the profile's `operations` mapping. For
example, if `profile.operations` contains `GET /orders/{order_id}/status`, use
this decorator on the simulated declaration in place of the standalone OAuth
guard and configure the app with `SemblanceAPI(security_profile=profile)`.

```python
@api.get(
    "/orders/{order_id}/status",
    dependencies=[Depends(profile.require("GET /orders/{order_id}/status"))],
)
def order_status(order_id: Annotated[int, Path(gt=0)]) -> OrderStatus:
    raise NotImplementedError
```

The selected policy also controls credentials, permissions, and quotas.
`Security(..., scopes=[...])` can add OAuth scopes when every credential
alternative can enforce them. Resolve the added scopes from the registered
parameter or decorator dependency and combine them with the policy's scopes.
Pass the effective scopes to the evaluator before it makes or audits the
operation decision. Use the same requirements to describe OpenAPI. Keep
combined and alternative credentials in the profile's policy.

For a native implementation of the same operation, attach a runtime for the
same profile to the FastAPI app and register the route with `SecurityRoute`.
The route wrapper runs the existing evaluator with the effective scopes from
route registration, including scopes declared on the dependency.
`profile.require()` verifies that the app's runtime belongs to that profile
and that the request already has an authorized context for the selected
policy, effective scopes, and matched operation.
Reject the request before the handler if the runtime is missing or mismatched,
if the policy cannot be resolved, or if the authorized context is missing or
belongs to a different operation. Treat missing or inconsistent wiring as a
server configuration error. Reuse the existing context for resource checks
and projection so a request consumes its quota once.

This example assumes `profile` has already been configured, `load_order()`
returns a record containing the fields the policy checks, and
`PublicOrderStatus` is the profile's projection model for this route. A
standalone app maps `SecurityError` to an HTTP response using the status and
headers supplied by the evaluator. When the profile configures controls, call
`runtime.controls.wrap()` to install request bounds and CORS before routing.
The middleware formatter audits a rejected request and returns the same
public error shape with a request ID. After including the router, call
`runtime.openapi_security()` for the operation to publish its effective
requirements and projection metadata. Adapters use their own error handlers.

```python
from typing import Annotated
from uuid import uuid4

from fastapi import APIRouter, Depends, FastAPI, Path, Request
from fastapi.responses import JSONResponse
from semblance.security import SecurityError, SecurityRuntime
from semblance.security_adapter import (
    SecurityRoute,
    authorize_resource,
    project_resource,
)
from semblance.security_controls import ControlDeniedError


ORDER_STATUS_PATH = "/orders/{order_id}/status"
ORDER_STATUS_OPERATION = f"GET {ORDER_STATUS_PATH}"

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
    ORDER_STATUS_PATH,
    dependencies=[Depends(profile.require(ORDER_STATUS_OPERATION))],
    response_model=PublicOrderStatus,
)
def native_order_status(request: Request, order_id: Annotated[int, Path(gt=0)]):
    order = load_order(order_id)
    authorize_resource(request, order)
    return project_resource(request, order.model_dump())


native_app.include_router(router)
runtime.openapi_security(
    native_app,
    applies_to=lambda method, path: f"{method} {path}" == ORDER_STATUS_OPERATION,
)
if runtime.controls is not None:
    runtime.controls.wrap(native_app, formatter=control_error)
```

### Enforcement and compatibility

- **App and transport controls.** Keep issuer lifecycle settings, CORS and CSRF
  configuration, trusted proxies, TLS and mTLS, request limits, clocks, and audit
  sinks on their app, gateway, or profile configuration. An annotated operation
  still participates in those controls. Signed requests and webhook policies
  use the existing bounded raw-body path when their operation requires it.
- **Native FastAPI.** Support ordinary `APIRouter` routes, including adapter
  routes wired to the policy runtime and route wrapper. Preserve
  adapter-specific errors. A policy that requires resource
  context denies access when that context is unavailable. Apply the native
  projection hook before serialization and describe the projected shape in
  OpenAPI. Document the full app, profile, and router wiring in a runnable
  example. Existing adapter routes may keep their registration and wire
  contracts.
- **Compatibility.** Routes may use a security annotation with inferred or
  explicit request and response models. Existing `oauth=`, `bearer_tokens=`,
  and profile configuration retain their behavior without a security
  annotation. Allow one Semblance policy selection per simulated route, in
  addition to ordinary FastAPI dependencies. A Semblance `Security()` declaration
  accepts the same parameter and decorator forms as `Depends()`. Reject a
  second policy selection, a policy key that differs from the route's method
  and path template, or a competing route-level credential declaration.
  When a custom guard and a Semblance policy are both required, enforce both.
  Reject unsupported or ambiguous declarations.
- **Combined OpenAPI requirements.** A required credential guard that
  declares an OpenAPI security scheme contributes that scheme to every
  representable policy alternative. If the policy accepts bearer or session
  credentials and the guard requires a separate API key, advertise one
  requirement containing bearer plus the key and another containing session
  plus the key. Merge scopes when both requirements use the same scheme and
  reject conflicting definitions for that scheme name. When a policy
  alternative can only be described in `x-semblance-security`, record the
  guard's requirement there as well. Retain the published request parameters
  of ordinary guards.
  [OpenAPI security requirements](https://spec.openapis.org/oas/v3.1.1.html#security-requirement-object)
- **Registration errors.** Inspect parameter annotations even when both models
  are explicit. An unresolved annotation could contain a security dependency,
  so stop registration and identify the parameter. Move annotated models or
  dependency aliases into a resolvable scope, or remove an unused placeholder
  parameter and use the explicit route configuration. Return annotations can be
  skipped when an explicit output or legacy DELETE determines the response.

## Fixture export

Supply request samples with `semblance export fixtures --requests FILE` or
pass the same mapping to `export_fixtures(app, output_path, requests=...)`.
Each key combines the uppercase HTTP method and the path as it appears in
OpenAPI. For a route declared as `/lookup/{id:int}`, use `GET /lookup/{id}`
with an `id` value in `path`. Use wire parameter names in `query` and HTTP
header names and string values in `headers`. The complete wire payload goes
in `json`, including any envelope declared with `Body(embed=True)`. Header
names are case-insensitive.

Save this as `request-samples.json` for a `202` route with a positive
`order_id`, a required `notify` query parameter, and an embedded `item` model.
The other samples send `X-Tenant` to the guarded sandbox route and supply
`42` to the converter-backed lookup route.

```json
{
  "POST /orders/{order_id}/items": {
    "path": {"order_id": 42},
    "query": {"notify": true},
    "json": {"item": {"sku": "widget-01"}}
  },
  "GET /sandbox/status": {
    "headers": {"X-Tenant": "sandbox"}
  },
  "GET /lookup/{id}": {
    "path": {"id": 42}
  }
}
```

```sh
semblance export fixtures orders:app --requests request-samples.json -o fixtures
```

Supplied values take precedence over documented request examples and defaults.
An explicit `json` value supplies the whole body. When a required input
cannot be filled, report the operation and the missing input on stderr and
continue exporting the other fixtures. If the sampled request fails, report
the operation and HTTP status. In either case, remove any stale fixture at
that operation's generated filename. Leave other fixture files alone. Detect
filename collisions between operations before changing the output directory,
so cleanup cannot remove another operation's fixture. Save JSON from
successful body-bearing responses, including `202`.

## Property testing

Use the `@pytest.mark.semblance_property_tests` marker and its endpoint
parameters to look up the route with `semblance_api.get_spec()`. Pass the
result to `test_endpoint(semblance_client, spec=spec)`. The helper uses the
resolved input sources to generate requests, expanding path values, encoding
query values under their wire names, and wrapping an embedded body under its
declared name. Allow a caller to supply an `input_strategy` for constraints
that require custom data, such as relationships between fields.

Assert the route's declared success status before validating its response
contract. For a `204`, check for an empty body. Reproduction output uses the
actual request sent by the helper. Existing model-based `test_endpoint()`
calls retain their current request construction and status checks.

## Implementation order

1. **Resolve signatures at registration.** Resolve `Annotated` metadata in the
   declaring function's namespace. Track HTTP inputs, dependencies, and
   response settings separately. Distinguish an omitted model from explicit
   `None`. Validate conflicts before appending the `EndpointSpec`. Raise a
   `TypeError` that names the method, path, offending option, and how to fix it.
   Preserve the declared callable's type and name.
2. **Register a generated FastAPI handler.** Pass the resolved signature and
   decorator dependencies through FastAPI's route registration. Validate
   collection identities once the complete set of routes is available. Feed the
   validated request into the existing simulation and expose its path, query,
   and body sources to `semblance validate`, the pytest plugin, and fixture
   export. Drive runtime and OpenAPI status and response models from the same
   registration. Build the successful response before committing generated
   records. Keep the explicit-model route behavior available.
3. **Reuse the security evaluator.** Resolve the operation policy and any
   added scopes from route registration before authentication. Keep gateway
   checks ahead of credential work and authorize validated resource inputs
   before protected operations. Apply each configured quota and audit decision
   once per request. Dependencies consume the authorized context and verify
   that it covers the route's requirements. Use the same resolved policy for
   OpenAPI and enforcement.
4. **Update guides and examples.** Lead with the scalar `limit` example, a
   no-input route, and a write using `Body(embed=True)` and `status_code=201`.
   Show a `204` DELETE and an explicit `response_model=` override. Introduce
   security with a header guard, then a scoped OAuth guard on a typed GET and
   an `httpx2` client that obtains a token. Finish with an operation policy
   and a native route that uses the resource and projection hooks. Cover
   `input=` and `output=` in migration guidance and show how to fix registration
   errors.

## Release acceptance

| Check | Expected result |
|---|---|
| Request and response parity | Compare native FastAPI and simulated contracts for scalar paths and queries, `Query()` models, aliases, constraints, defaults, embedded JSON, and routes without request fields. Check that `GET /orders?limit=3` generates three orders. Verify `response_model=` precedence, response filtering, and `201` in HTTP and OpenAPI. Check that `status_code=204` with `-> None` emits zero body bytes and omits response content in OpenAPI. Retest existing explicit models, legacy DELETE, pagination, and stateful CRUD. |
| Inferred DELETE bodies | Verify that an unwrapped required model accepts its JSON fields and rejects an omitted body. Verify that a required embedded model accepts its named envelope and rejects an unwrapped payload. Check that optional models accept an omitted body and bind supplied fields in the declared shape. Verify the corresponding OpenAPI schema and required flag. A declaration with no body parameter omits `requestBody`. Retest the optional body on DELETE with explicit `input=`. |
| Typed path identity | Store a record with integer ID `42`. Use `/orders/0042` for inferred GET, PUT, PATCH, and DELETE routes and verify that each uses the same stored record as `/orders/42`. Verify that policy checks and `FromInput` receive the validated integer. |
| Stateful path converters | Register inferred PUT and DELETE at `/orders/{id:int}`. PUT `/orders/42` and verify that `GET /orders` lists ID `42`. DELETE `/orders/42`, check for `204`, and verify that the collection is empty. Confirm that an operation policy keyed by `/orders/{id:int}` still applies. |
| Stateful write persistence | Reject bodyless stateful writes. Reject new stateful POST, PUT, and PATCH declarations with list or pagination outputs. Follow successful single-record writes with GET requests and verify the created or changed record. Retest legacy explicit list POST and stateless list and bodyless writes. For a legacy stateful DELETE by ID with `output=Model`, verify removal, an empty `204` response, and a `204` entry in place of the legacy `200` schema. Check that a stateless DELETE with the same explicit models still returns a model-backed response. |
| Stateful response failures | Configure a projection that requires a field absent from the generated record. Verify that a failed POST returns `500` and that a subsequent GET shows no new record. Trigger a projection failure for PUT and PATCH and read back the original record. On a successful projected write, verify that the response uses the chosen success status and that the full generated record, including its ID, is saved. |
| Stateful item identity | Reject a new PUT or PATCH without an item ID and reject a model that only has `id` for `/orders/{order_id}`. With a Python field `order_id` serialized as `id`, PUT and PATCH `/orders/42`. Follow each write with `GET /orders/42` and assert the updated record and wire ID `42`. Verify that a record whose validated identity differs from the path leaves stored state untouched. |
| Collection POST identity | Declare `POST /orders` before `GET /orders/{order_id:int}`. POST a record with `order_id` serialized as `id`, then GET the item using the returned `id`. Verify that app construction and `semblance validate` report a POST model missing `order_id` or conflicting item ID names. Verify that a generated ID that fails item GET path validation leaves the collection untouched. |
| General dependencies | Test both parameter forms and decorator guards, sync and async sub-dependencies, default caching and `use_cache=False`, test overrides, and dependency inputs in OpenAPI. Assert that guard rejection skips generation and state changes, and that the declaration's body is never called. |
| Dependency body binding | Verify that a dependency can supply the sole body and that OpenAPI describes it. Reject a route body plus a nested dependency body and two distinct dependency bodies before registering either route. A shared body dependency referenced through two branches still yields one body parameter. |
| Grouped query compatibility | On FastAPI 0.115.0 and the development CI version, send a request with grouped query fields and a query parameter consumed by a dependency. Verify both bindings and assert the generated OpenAPI parameter names, aliases, required flags, constraints, and defaults. Verify the registration error for the same combination with `extra="forbid"`. |
| Mounted dependency overrides | Send requests through the parent after calling `mount_into()`. Check that a parent override leaves the child's dependency active. Set an override on the returned child, check that the mounted route uses it, then clear it and check that the original dependency runs again. |
| OAuth and OpenAPI | Serve the configured FastAPI instance using `semblance run orders:app`. Exercise client credentials and authorization code with PKCE. Verify `401` and its challenge for missing, invalid, expired, or revoked tokens, `403` for insufficient scope, and `200` with the order ID bound by `FromInput`. Verify the native handler receives the verified principal. Test default URLs and a custom token path under a prefix configured on the router factory. Check both documented mounts at `/simulation`, using `parent.mount()` with the configured app and `mount_into()` with router inclusion on the returned child. From each mounted OpenAPI document, obtain a token at its advertised URL and append a protected path to its server URL. Call that resource with the token and verify `200`. Generate OpenAPI for the same app before mounting and at two different prefixes to check that each document has the correct URLs. Set `include_authorize=False` on an issuer with both grants enabled and verify that OpenAPI advertises client credentials only. |
| Policy parity | Run the 0.12 protocol and scenario fixtures through equivalent annotated and configured routes. Cover combined and alternative credentials, resource and tenant denial, response filtering before serialization, quotas and audit events, and signed requests. Check that denied operations leave protected state untouched and that OpenAPI describes the enforced requirements. Verify that a projected POST returns `201` with only the allowed fields and documents the same status and shape. Exercise resource authorization and projection through the native example. |
| Supplied fields and write policy | Send an inferred PATCH with an embedded body that omits an aliased protected field. Verify that a caller without its write role can change an allowed field when the replacement keeps the protected value. Send the same body with the protected field explicitly set to its default and verify `403` with state intact. Omit the field again and generate a replacement that changes it. Verify that the existing replacement check denies the write. |
| Native policy wiring | Test the native example with the correct runtime, no runtime, a different profile's runtime, and a router that does not establish a verified context. Verify that missing or mismatched wiring stops the request before the handler loads a record. With the correct wiring, verify authorized projection, resource denial, and a single operation evaluation per request. |
| Native middleware | Configure CORS and a body limit on the native example's profile. Verify the configured headers on a CORS preflight. Send a streamed request body that exceeds the limit without a `Content-Length` header. Verify a formatted `413` with a request ID, one audit event with that ID, and zero handler calls. |
| Combined OpenAPI requirements | For a route that accepts either of two policy credentials and independently requires an API key guard, verify that each policy credential works with the key, that each alone is denied, and that the key alone is denied. Assert that OpenAPI has two alternatives and that each contains the guard's scheme and the corresponding policy scheme. Verify effective scopes, credential requirements, and projection metadata on the native app. |
| Added operation scopes | For both a generated route and a native route, use a token that satisfies the base policy but lacks an added scope. Verify `403`, one operation denial audit event, no allow event, and no handler or protected work. Verify that a token with all effective scopes succeeds and that OpenAPI documents the combined requirement. Cover parameter and decorator declarations. |
| Registration failures | Missing, unresolved, ambiguous, and unsupported declarations fail without a partial endpoint spec. Cover bare query-model annotations on GET, path aliases that differ from their template names, `response_model=None`, conflicting model options and field sources, mismatched statuses and bodies, mismatched operation keys, competing auth declarations, and scopes an accepted credential path cannot enforce. |
| Fixture export | Run the documented CLI command with the sample JSON. Verify that `orders_order_id_items_POST.json` contains the successful `202` response and that the `X-Tenant` header produces `sandbox_status_GET.json`. Verify that the converter-backed lookup consumes the `GET /lookup/{id}` sample and writes `lookup_id_GET.json` with ID `42`. Run the Python export with the same mapping. Check case-insensitive header names, fallback to documented request examples and defaults, and explicit sample precedence. Re-export into the same directory with a missing required input and with a sample that gets `403`. Verify in each case that the operation diagnostic appears, its previous fixture is removed, and other operations still export. Verify that a filename collision is detected before fixtures are modified. |
| Pytest workflow | Run pytest with the installed plugin, `@pytest.mark.semblance_property_tests`, the standard fixtures, and `test_endpoint(semblance_client, spec=spec)`. Exercise an inferred POST with a constrained path, an aliased required query parameter, and embedded JSON. Verify the serialized request, validate the declared `202` response, and check that the helper fails on `200` for the same route. Retest the existing model-based invocation. |
| Tools and types | `get_spec()`, `semblance validate`, fixture export, and the pytest plugin use the same resolved HTTP inputs and response contract. Verify `as_fastapi()`, `mount_into()`, and a native `APIRouter` using the same dependency. Use installed-wheel type checks for reusable aliases, the decorated callable, and injected values. |
| Documentation and packaging | Run the executable docs example, strict MkDocs build, Ruff, mypy, the core and adapter CI suites, and wheel/sdist validation. Record the additive syntax in the core changelog and publish the core release. |
