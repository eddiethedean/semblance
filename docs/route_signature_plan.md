# Phase 0.13 — Route models and security from function signatures

**Target release:** `semblance` 0.13.0 (`v0.13.0`).
**Status:** Planned.

Declare Pydantic request and response models with a function signature and
protect the route with a typed FastAPI dependency. This example uses an issuer
configured as shown in the [OAuth guide](guides/oauth.md). The helper names and
signatures here are proposed for 0.13.

```python
from typing import Annotated

from fastapi import Query, Security
from semblance.security import Principal, require_oauth

order_access = require_oauth(issuer)
OrderReader = Annotated[
    Principal, Security(order_access, scopes=["orders:read"])
]

@api.get("/order-status")
def order_status(
    query: Annotated[OrderQuery, Query()],
    principal: OrderReader,
) -> OrderStatus:
    raise NotImplementedError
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
declared protection before returning the simulated response. `FromInput` still
binds the order ID from the validated query. The function body is a placeholder
for a Semblance route. A native FastAPI route can use the same dependency to
receive a verified `Principal` and run its own handler. See FastAPI's
[current user pattern](https://fastapi.tiangolo.com/tutorial/security/get-current-user/)
and [OAuth scopes](https://fastapi.tiangolo.com/advanced/security/oauth2-scopes/).

## Public contract

| Registration | Input | Output |
|---|---|---|
| GET, POST, PUT, PATCH | Use explicit `input=` when supplied. Otherwise infer from the parameter annotation. | Use explicit `output=` when supplied. Otherwise infer from the return annotation. |
| DELETE with explicit `input=` | Use the supplied model. | Use explicit `output=` when supplied. Omitting it keeps the existing no-body behavior, regardless of the placeholder's return annotation. |
| DELETE with inferred input | Infer from the parameter annotation. | Use explicit `output=` when supplied. Otherwise require a supported return annotation, with `-> None` selecting the no-body behavior. |

- Infer input from one named parameter annotated with a concrete Pydantic
  `BaseModel` subclass. A supported security dependency is a separate parameter.
  Accept positional-or-keyword and keyword-only parameters without defaults.
  Use an explicit empty input model for routes with no request fields. The
  parameter name is a local name and does not wrap request data.
- GET accepts `query: OrderQuery` and `Annotated[OrderQuery, Query()]`. POST,
  PUT, and PATCH accept a bare model and `Annotated[Model, Body()]`. Accept
  these markers when they match the method and use default settings. Reject
  conflicting sources or unsupported marker options. DELETE retains its optional
  body and path-field merge rules. All methods preserve path-field precedence.
- Support the output shapes already available to the method, including a model,
  `list[Model]`, `PaginatedResponse[Model]`, and `PageSlice[Model]` where applicable.
  Keep existing validation for options such as `page_table`. Explicit `output=None`
  and inferred `-> None` select the same DELETE behavior. Stateful deletion keeps
  its existing `204` response when it removes a stored resource.
- Support runtime annotations and module-level names that can be resolved at
  registration, including reusable `Annotated` aliases,
  `from __future__ import annotations`, and quoted model references.
- For an inferred input, reject untyped or extra request parameters,
  positional-only parameters, variadics, defaults, raw scalar types, and unions.
  Reject missing or unsupported inferred return annotations, including unions
  and `None` outside DELETE. Pydantic field metadata such as
  `Annotated[str, FromInput("order_id")]` continues to work inside a model.

## Security annotations

- **0.11 OAuth.** `Depends(require_oauth(issuer))` requires a live issuer token.
  `Security(require_oauth(issuer), scopes=[...])` also requires the listed
  scopes. Use the existing issuer to verify the token, expiry, and revocation,
  and return only verified identity and scope data. A token grant that identifies
  only an OAuth client yields a client principal. Reuse the configured OAuth HTTP
  paths and enabled flows in OpenAPI. Client credentials, PKCE, refresh,
  revocation, and consent still use the issuer and HTTP router configuration.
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
  Document the standard `dependencies=[Depends(...)]` form for native routes
  that need a guard without receiving the principal. Existing adapter routes may
  keep their current registration and wire contracts.
- **Compatibility.** Routes may use a security annotation with inferred or
  explicit request and response models. Existing `oauth=`, `bearer_tokens=`,
  and profile configuration retain their behavior without a security
  annotation. Allow one Semblance security dependency per simulated route.
  It may refer to the configured app profile. Reject a second security
  dependency, an operation-policy mismatch, or a competing route-level
  credential declaration. Reject unsupported `Depends` and `Security` metadata
  on simulated routes during registration. Also reject `Depends` or `Security`
  used as a parameter default on simulated routes, with a message showing the
  supported `Annotated` form. Native FastAPI routes retain general dependency
  injection and their normal default syntax.
- **Registration errors.** Inspect parameter annotations even when both models
  are explicit. An unresolved annotation could contain a security dependency,
  so stop registration and identify the parameter. Move annotated models or
  dependency aliases into a resolvable scope, or remove an unused placeholder
  parameter and use the explicit route configuration. Return annotations can be
  skipped when an explicit output or legacy DELETE determines the response.

## Implementation order

1. **Resolve signatures at registration.** Use a private sentinel for omitted
   models so explicit `output=None` remains distinct from omission. Resolve
   parameter annotations with their `Annotated` metadata in the declaring
   function's namespace. Classify a Semblance security dependency separately from
   the request model. Validate conflicts before appending the `EndpointSpec`.
   Raise a `TypeError` that names the HTTP method, path, offending annotation or
   option, and how to fix it. Preserve the original callable's type and name.
2. **Reuse the generated handlers and policy evaluator.** Register the supported
   dependency on the generated FastAPI route and carry the verified security
   context through request validation, generation, and response projection.
   Preserve the 0.12 enforcement order, including gateway checks before credential
   work and resource checks on validated input before protected reads or writes.
   Authenticate once and apply each configured quota and audit decision once
   per request.
   Use the same resolved policy for enforcement and OpenAPI. Preserve the
   distinction between combined requirements and alternatives when exporting
   OpenAPI, and check that operation scopes match what the evaluator enforces.
3. **Update guides and examples.** Add the inferred OAuth route to the API
   reference and OAuth guide. Include a runnable `httpx2` client that obtains an
   access token and calls the protected GET. Add a 0.12 profile example with a
   resource-level denial and a native FastAPI route using the same dependency.
   Document mixed forms, DELETE behavior, and registration errors.

## Release acceptance

| Check | Expected result |
|---|---|
| Equivalent registrations | Inferred and explicit routes yield equivalent endpoint specs, successful responses, Pydantic validation errors, and OpenAPI request and response schemas. Compare GET query and path input, POST/PUT/PATCH JSON, DELETE with and without a generated body, list and pagination outputs, and stateful CRUD. |
| OAuth and OpenAPI | Exercise client credentials and authorization code with PKCE. Verify `401` for missing, invalid, expired, or revoked tokens, `403` for an otherwise valid token missing a required scope, and `200` for a permitted request. Check the challenge, the documented flows and scopes, and that the generated response carries the order ID through `FromInput`. |
| Policy parity | Run the 0.12 protocol and scenario fixtures through equivalent annotated and configured routes. Cover combined and alternative credentials, resource and tenant denial, response filtering before serialization, quotas and audit events, and signed requests. Check that denied operations leave protected state untouched and that OpenAPI describes the enforced requirements. |
| Registration failures | Missing, unresolved, ambiguous, and unsupported annotations fail during registration without a partial endpoint spec. Test reusable aliases, postponed annotations, mixed explicit and inferred models, legacy DELETE, unsupported dependencies, competing auth declarations, and scope requirements that an accepted credential path cannot enforce. |
| Tools and types | `get_spec()`, `semblance validate`, and the pytest plugin see the resolved models. Verify `as_fastapi()`, `mount_into()`, and a native `APIRouter` using the same dependency. Use installed-wheel type checks to verify the decorated callable and injected principal type. |
| Documentation and packaging | Run the executable docs example, strict MkDocs build, Ruff, mypy, the core and adapter CI suites, and wheel/sdist validation. Record the additive syntax in the core changelog and publish the core release. |
