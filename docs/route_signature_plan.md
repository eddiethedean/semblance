# Phase 0.13 — Route models and security from function signatures

**Target release:** `semblance` 0.13.0 (`v0.13.0`).
**Status:** Planned.

Declare Pydantic request and response models with a function signature and
protect the route with a typed FastAPI dependency. This example uses an issuer
configured as shown in the [OAuth guide](guides/oauth.md). The helper names and
signatures here are proposed for 0.13.

```python
from typing import Annotated

from fastapi import Path, Query, Security
from pydantic import BaseModel
from semblance import FromInput
from semblance.oauth_http import OAuthPaths, create_oauth_router
from semblance.security import Principal, require_oauth


class OrderQuery(BaseModel):
    include_history: bool = False


class OrderStatus(BaseModel):
    order_id: Annotated[int, FromInput("order_id")]
    status: str


oauth_prefix = "/auth"
oauth_router = create_oauth_router(
    issuer, paths=OAuthPaths(token="/token"), include_authorize=False
)
order_access = require_oauth(issuer, router=oauth_router, router_prefix=oauth_prefix)
OrderReader = Annotated[
    Principal, Security(order_access, scopes=["orders:read"])
]

@api.get("/orders/{order_id}/status")
def order_status(
    order_id: Annotated[int, Path(gt=0)],
    query: Annotated[OrderQuery, Query()],
    principal: OrderReader,
) -> OrderStatus:
    raise NotImplementedError


app = api.as_fastapi()
app.include_router(oauth_router, prefix=oauth_prefix)
```

For the [0.12 security profile](api_security_simulation_plan.md), use the
named operation's dependency in the same signature:

```python
from fastapi import Depends

OrderReader = Annotated[
    Principal, Depends(profile.require("get-order-status"))
]
```

Semblance registers the dependency on its generated route and enforces the
declared protection before returning the simulated response. `FromInput` binds
the order ID from the validated path. The function body is a placeholder
for a Semblance route. A native FastAPI route can use the same dependency to
receive a verified `Principal` and run its own handler. See FastAPI's
[current user pattern](https://fastapi.tiangolo.com/tutorial/security/get-current-user/)
and [OAuth scopes](https://fastapi.tiangolo.com/advanced/security/oauth2-scopes/).

## Public contract

| Registration | Request | Response |
|---|---|---|
| GET, POST, PUT, PATCH | Use explicit `input=` when supplied. Otherwise infer request parameters from the signature. | Use explicit `output=` or `response_model=` when supplied. Otherwise infer from the return annotation. |
| DELETE with explicit `input=` | Use the supplied model. | Use explicit `output=` or `response_model=` when supplied. Omission keeps the existing no-body behavior, regardless of the placeholder's return annotation. |
| DELETE with inferred input | Infer request parameters from the signature. | Use an explicit response model when supplied. Otherwise require a supported return annotation, with `-> None` selecting a `204` response. |

### Request parameters and models

- Infer typed path parameters by name from the route template. Respect
  `Annotated[int, Path(gt=0)]` and other FastAPI path constraints. For scalar
  query parameters, support FastAPI's name-based inference, `Query()` metadata,
  optional annotations such as `str | None`, and ordinary defaults.
- Support a Pydantic query model with `Annotated[OrderQuery, Query()]` and keep
  the bare-model shorthand on GET. Support one Pydantic JSON body, with a bare
  annotation or `Body()` on POST, PUT, and PATCH. Honor `Body(embed=True)` so
  both the runtime and OpenAPI use the named JSON envelope. DELETE retains its
  optional-body behavior. A route with no request fields needs no empty model
  in the declaration or artificial request body in OpenAPI.
- Support a single query model or individual scalar query parameters on a
  route. Keep native binding for request parameters declared by dependencies and
  test their interaction with query models across supported FastAPI versions.
- Let FastAPI and Pydantic apply aliases, bounds, lengths, and validation
  defaults. Preserve the wire aliases in OpenAPI. Use validated Python field
  and parameter names for `FromInput`, resource authorization, and simulation
  options. An embedded body supplies the same model fields after validation.
  Preserve path-field precedence for existing explicit models. Reject duplicate
  fields across inferred sources when they would make a link or policy reference
  ambiguous, and reject conflicting request markers with an explicit `input=`.
- Support runtime annotations and module-level names that resolve at
  registration, including `Annotated` aliases, postponed annotations, and
  quoted references. Reject unsupported signatures and binding options with a
  registration error. Keep multiple JSON body models and grouped header and
  cookie models for a later phase.

### Response models and status codes

- `response_model=` is a FastAPI-style spelling for an explicit simulation
  response model. Either explicit spelling takes precedence over the return
  annotation. Passing both is a registration error.
- Support the output shapes already available to the method, including a model,
  `list[Model]`, `PaginatedResponse[Model]`, and `PageSlice[Model]` where applicable.
  Preserve public response-model filtering and options such as `page_table`.
  Pydantic field metadata such as `Annotated[int, FromInput("order_id")]`
  continues to work inside the model.
- `status_code=` selects a `2xx` success status, with `201` and bodyless `204`
  supported in runtime responses and OpenAPI. A declared `204` requires a
  bodyless output declaration such as `-> None`. Reject a response model with a
  bodyless status. Allow explicit `output=None` or `response_model=None` for
  bodyless routes. Outside DELETE, require `status_code=204` to use `None`.
  Reject bodyless POST, PUT, and PATCH at registration when stateful mode is
  enabled. Those writes use a generated output model as the record they
  persist and require a body-bearing success response.
  Preserve `204` for successful stateful deletion and reject incompatible status
  overrides for that route behavior.

## FastAPI dependencies

A route can reuse an application guard without adding a parameter to the
declaration. The guard's header is part of the route's OpenAPI contract.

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
  explicit models. Parameter dependencies provide values to the generated
  handler. Decorator dependencies run as guards without a handler argument.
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
- Test the minimum supported FastAPI version as well as the version used in
  CI. Keep `as_router()`, class shorthand `Depends()`, and parity for advanced
  dependency lifecycles as follow-up work. See FastAPI's
  [dependencies guide](https://fastapi.tiangolo.com/tutorial/dependencies/),
  [decorator guards](https://fastapi.tiangolo.com/tutorial/dependencies/dependencies-in-path-operation-decorators/),
  and [test overrides](https://fastapi.tiangolo.com/advanced/testing-dependencies/).

## Security annotations

- **0.11 OAuth.** `Depends(order_access)` requires a live issuer token.
  `Security(order_access, scopes=[...])` also requires the listed
  scopes. Use the existing issuer to verify the token, expiry, and revocation,
  and return only verified identity and scope data. A token grant that identifies
  only an OAuth client yields a client principal. Client credentials, PKCE,
  refresh, revocation, and consent still use the issuer and HTTP router
  configuration.
- **OAuth URLs and flows.** The router returned by `create_oauth_router()`
  carries its issuer, configured paths, and enabled HTTP endpoints. Pass that
  router and its full inclusion prefix to `require_oauth()`, as in the example.
  Reject an issuer/router mismatch. Compose token and authorization URLs from
  the router paths and prefix. Publish them relative to the OpenAPI server,
  such as `auth/token` against `/simulation/`. Keep a trailing slash on the
  generated server base so URL resolution retains the app's mount or ASGI
  `root_path`. Advertise a flow only
  when the issuer enables its grant and the router exposes all required
  endpoints. For example, `include_authorize=False` omits authorization code
  from OpenAPI even when the engine enables that grant.
  [OpenAPI relative URLs](https://spec.openapis.org/oas/v3.1.html#relative-references-in-api-urls)
- **0.12 operation policies.** `Depends(profile.require(operation))` selects the
  existing policy for credentials, permissions, resource and tenant checks,
  quotas, response projection, and audit. Support `Security(..., scopes=[...])`
  for an OAuth policy when the extra scopes can be enforced for every credential
  path. Those scopes are cumulative with the policy. Reject a scope declaration
  if any accepted credential path could bypass it. Keep combined and alternative
  credential requirements in the profile's policy.
- **App and transport controls.** Keep issuer lifecycle settings, CORS and CSRF
  configuration, trusted proxies, TLS and mTLS, request limits, clocks, and audit
  sinks on their app, gateway, or profile configuration. An annotated operation
  still participates in those controls. Signed requests and webhook policies
  use the existing bounded raw-body path when their operation requires it.
- **Native FastAPI.** Make the same typed dependencies callable by ordinary
  `APIRouter` routes, including adapter routes. Use the 0.12 integration hooks
  to supply validated resource context and preserve adapter-specific errors.
  A policy that requires resource context denies access when that context is
  unavailable. A native route with restricted response fields must use the
  projection hook before serialization. Document this wiring with a complete
  native route example.
  Use `dependencies=[Depends(...)]` on a native or simulated route that only
  needs a guard. Existing adapter routes may keep their registration and wire
  contracts.
- **Compatibility.** Routes may use a security annotation with inferred or
  explicit request and response models. Existing `oauth=`, `bearer_tokens=`,
  and profile configuration retain their behavior without a security
  annotation. Allow one Semblance policy selection per simulated route, in
  addition to ordinary FastAPI dependencies. A Semblance `Security()` declaration
  accepts the same parameter and decorator forms as `Depends()`. Reject a
  second policy selection, an operation-policy mismatch, or a competing
  route-level credential declaration. When a custom guard and a Semblance policy
  are both required, enforce both. Preserve combined and alternative security
  requirements in OpenAPI. Reject unsupported or ambiguous declarations.
- **Registration errors.** Inspect parameter annotations even when both models
  are explicit. An unresolved annotation could contain a security dependency,
  so stop registration and identify the parameter. Move annotated models or
  dependency aliases into a resolvable scope, or remove an unused placeholder
  parameter and use the explicit route configuration. Return annotations can be
  skipped when an explicit output or legacy DELETE determines the response.

## Implementation order

1. **Resolve signatures at registration.** Resolve `Annotated` metadata in the
   declaring function's namespace. Track HTTP inputs, dependencies, and
   response settings separately. Distinguish an omitted model from explicit
   `None`. Validate conflicts before appending the `EndpointSpec`. Raise a
   `TypeError` that names the method, path, offending option, and how to fix it.
   Preserve the declared callable's type and name.
2. **Register a generated FastAPI handler.** Pass the resolved signature and
   decorator dependencies through FastAPI's route registration. Feed the
   validated request into the existing simulation and expose its path, query,
   and body sources to `semblance validate`, the pytest plugin, and fixture
   export. Drive runtime and OpenAPI status and response models from the same
   registration. Keep the explicit-model route behavior available.
3. **Reuse the security evaluator.** Carry verified context from dependencies
   into the existing policy pipeline. Keep gateway checks ahead of credential
   work and authorize validated resource inputs before any protected read or
   write. Apply each configured quota and audit decision once per request. Use
   the same resolved policy for OpenAPI and enforcement, including operation
   scopes and combinations of credential requirements.
4. **Update guides and examples.** Include a runnable protected GET with typed
   path and query inputs and an `httpx2` client that obtains its token. Add a
   policy and an ordinary dependency example, plus a no-input route and a write
   route using `Body(embed=True)` and `status_code=201`. Document model
   overrides, bodyless responses, and registration errors.

## Release acceptance

| Check | Expected result |
|---|---|
| Request and response parity | Compare native FastAPI and simulated contracts for scalar paths and queries, query models, aliases, constraints, defaults, embedded JSON, and routes without request fields. Verify `response_model=` precedence, response filtering, `201`, and bodyless `204` in both HTTP and OpenAPI. Retest existing explicit models, DELETE behavior, pagination, and stateful CRUD. |
| Stateful write persistence | Reject bodyless `204` POST, PUT, and PATCH declarations in stateful mode, including `-> None` and explicit `output=None` or `response_model=None`. Follow successful model-backed POST, PUT, and PATCH with GET requests and verify the created or changed record. Verify bodyless writes in stateless mode. |
| General dependencies | Test both parameter forms and decorator guards, sync and async sub-dependencies, default caching and `use_cache=False`, test overrides, and dependency inputs in OpenAPI. Assert that guard rejection skips generation and state changes, and that the declaration's body is never called. Test on the minimum supported FastAPI version and the CI version. |
| Mounted dependency overrides | Send requests through the parent after calling `mount_into()`. Check that a parent override leaves the child's dependency active. Set an override on the returned child, check that the mounted route uses it, then clear it and check that the original dependency runs again. |
| OAuth and OpenAPI | Exercise client credentials and authorization code with PKCE. Verify `401` and its challenge for missing, invalid, expired, or revoked tokens, `403` for insufficient scope, and `200` with the order ID bound by `FromInput`. Use a custom token path under a router prefix and mount the app under a nonempty path. Resolve the OpenAPI token URL and exchange credentials at that URL. Set `include_authorize=False` on an issuer with both grants enabled and verify that OpenAPI advertises client credentials only. |
| Policy parity | Run the 0.12 protocol and scenario fixtures through equivalent annotated and configured routes. Cover combined and alternative credentials, resource and tenant denial, response filtering before serialization, quotas and audit events, and signed requests. Check that denied operations leave protected state untouched and that OpenAPI describes the enforced requirements. |
| Registration failures | Missing, unresolved, ambiguous, and unsupported declarations fail without a partial endpoint spec. Cover conflicting model options and field sources, mismatched statuses and bodies, competing auth declarations, and scopes an accepted credential path cannot enforce. |
| Tools and types | `get_spec()`, `semblance validate`, fixture export, and the pytest plugin use the same resolved HTTP inputs and response contract. Verify `as_fastapi()`, `mount_into()`, and a native `APIRouter` using the same dependency. Use installed-wheel type checks for reusable aliases, the decorated callable, and injected values. |
| Documentation and packaging | Run the executable docs example, strict MkDocs build, Ruff, mypy, the core and adapter CI suites, and wheel/sdist validation. Record the additive syntax in the core changelog and publish the core release. |
