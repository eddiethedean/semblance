# SOLID refactor for Phase 0.13

Historical proposal based on `07b5ffa`. See [Architecture](architecture.md)
for the released design. Keep `SemblanceAPI` as the
public builder. Extract the route lifecycle in eight stages, starting with
explicit model validation. Move app assembly after the request and
write operations so it can call them directly.

The 2,516 lines of `api.py` include Pydantic schema manipulation, route
registration, access checks and record persistence. The Phase 0.13 rebase
brought the path validation fix in [PR #147](https://github.com/eddiethedean/semblance/pull/147)
into conflict with the new generated handlers. After this refactor a similar
Pydantic fix should touch the input module and its tests. A change to response
projection should leave the transaction code alone.

Preserve the [route contract](route_signature_plan.md), [public examples](guides/route-signatures.md)
and [package boundaries](architecture.md). Keep package versions, public
decorator signatures, configuration precedence, subclass construction and
plugin APIs stable. OAuth grant storage, vendor simulation logic and new
public extension APIs belong in separate proposals.

## Delivery sequence

Each row is a proposed PR targeting `codex/phase-0.13`.
Review each change against the preceding revision. Keep one active
implementation of each operation so a comparison cannot consume a second
quota or write twice.

| PR | Depends on | Change | Evidence for review |
| --- | --- | --- | --- |
| 1 | Baseline | Characterize shared state and failure recovery. | Tests pass on the original implementation. |
| 2 | 1 | Move explicit path validation behind the existing wrapper. | Aliases, defaults, nested identity and error responses match on both FastAPI versions. |
| 3a | 2 | Extract single-route registration. | Invalid decorators leave the builder empty. Public typing and spec imports work. |
| 3b | 3a | Share route-set analysis with the CLI. | Both registration orders resolve the same reader. Each caller retains its error reporting. |
| 4 | 3b | Extract the request preamble and read operations. | Denied requests skip generation. Seeded results, page visibility and counters match. |
| 5a | 4 | Extract response rendering. | Encoded IDs, statuses, projections, headers and serializer call counts match. |
| 5b | 5a | Extract the synchronous write transaction. | A failed render permits retry. Concurrent creates commit a single record. |
| 6 | 3b, 5b | Move FastAPI app construction and dispatch. | Two builds share the correct state. Mounted overrides and audit counts match. |
| 7 | 6 | Compose the OpenAPI transformations. | Repeated direct and mounted requests produce the correct schemas. |
| 8 | 7 | Isolate sampling metadata and remove temporary delegates. | CLI, pytest, plain FastAPI export and installed-wheel checks pass. |

There are two release checkpoints. After 3b, registration and validation work with
the existing request path. After 5b, the extracted operations work with the
existing app builder. Verify the full branch workflow at both points.

### Coordinate native routes

[PR #156](https://github.com/eddiethedean/semblance/pull/156) proposes binary
and streaming handlers. It overlaps with registration, routing, the CLI and
export. Keep PRs 1 and 2 independent of it. Before 3a, check the actual
integrated tip. If native routes have landed, use their ordered declarations
and run `tests/test_native_routes.py`. Otherwise continue with the existing
generated specs and apply the following requirements when integrating #156.

- Preserve declaration order across route kinds and check duplicates across
  the combined list. Expose only simulation specs to the pytest plugin.
- FastAPI executes native handlers. Generated handlers use the declaration's
  signature and never call its body. Exclude native handlers from automatic
  sampling and retain their OpenAPI entries.
- Keep the proposed operation-level policy restriction for native routes.
  Preserve the separate resource and projection hooks on existing adapter
  routes.

## Ownership and contracts

Apply **single responsibility** at the point each decision can be made.
Registration knows one declaration. App construction knows all readers,
writers and middleware. A request supplies the actual dependency overrides,
caller and mount. Keep these data lifetimes distinct.

| Owner | Data and regression check |
| --- | --- |
| Builder | One store and lock, route limiter and simulation scenario index. A second app built from the same builder sees writes, `clear_store()`, a shared limit and the next scenario step. A fresh builder starts independently. |
| Generated app | Create a fresh security runtime, audit history, OpenAPI cache and dependency override dictionary. `mount_into()` returns the serving child. |
| Request | Keep the verified context, supplied names, nested validation replay queues and mount prefix local. Reset context tokens in `finally`, including after exceptions. |
| Adapter mock | Each mock retains its own runtime, issuer and fixture state across app builds. Keep the explicit reset and fixture reload semantics. |

The modules below live under `src/semblance/` in the proposed
design. Use **interface segregation** by passing only the data each
operation consumes.

| Consumer | Pass in | Return or effect |
| --- | --- | --- |
| `_registration.py` | Declaration, decorator options, stateful flag and profile | A complete `EndpointSpec`. The builder alone appends it. |
| `_collections.py` | Ordered specs and stateful mode | Lookup by collection path with the ID field and optional GET spec. |
| `_execution.py` | Spec, FastAPI values, request and the builder-owned simulation state | Validated model, effective seed and supplied field names for the selected operation. |
| `_responses.py` | Source value, response contract, request context and optional public ID check | An ordinary FastAPI return value or the completed HTTP response for a projected result or persisted write. |
| `_writes.py` | Store, item identity, supplied fields and request-bound functions for generation, authorization and rendering | The completed result. Mutation happens only after successful rendering. |
| `_app.py` | Ordered declarations, resolved collections, middleware, profile and builder-owned state | A fresh FastAPI app with the selected handlers and schema installation. |

Keep `_endpoint.py` independent of the builder. Let `_app.py` connect the
request, rendering and write functions. Avoid passing `SemblanceAPI` through
these modules or recreating it as a service container. Reuse the existing
visibility predicate for lists and `LinkProtocol` with `register_link` for
custom fields.

## Implementation details

### 1. Establish the regression baseline

Reuse `test_stateful_collection_identity_and_converter_round_trip` in
`tests/test_route_signatures.py`. Create order `42` with `201`, PATCH
`/orders/0042` with `202`, read back the same order at `/orders/42` and
DELETE it with an empty `204` response. Compare these four representations
at the relevant boundary.

| Use | Expected value |
| --- | --- |
| Spec lookup and policy selection | `GET /orders/{order_id:int}` |
| OpenAPI and request sample key | `GET /orders/{order_id}` |
| Store lookup | Collection `/orders`, field `order_id`, integer `42` |
| Public JSON and follow-up request | `{"id": 42, "label": "first"}` on creation, then `GET /orders/42` |

Add focused coverage for the following gaps. Use fresh builders per test and
run the same tests against the baseline and each candidate.

- Build two apps from one profiled builder. Verify shared store clearing and
  separate overrides and runtimes. On separate routes, freeze the limiter's
  clock and expect `200` then `429` across apps, and configure a two-step
  scenario that yields `418` then `200`.
- Fail validation after capturing a nested default. Repeat with a valid
  request using the same model and path. Assert a fresh default for the new
  request and one factory call per intended occurrence.
- Use two clients on separate threads with a common builder. Synchronize
  before sending POSTs for the same ID with different labels. Expect one
  `201`, one `409`, and one row matching the successful response in both
  list and item reads. Keep the barrier outside the store lock.

### 2. Isolate explicit path inputs

Move `_NestedResult` through `_validate_path_input` and the model merge in
`_merge_path_params` to `_path_input.py`. Use `resolve_binding(wrap_explicit=...)`
for the annotation. Keep the compiled validator cache keyed by model and path
field names. Preserve validator order, union choice, aliases and identity of
nested defaults. Translate validation failures at the HTTP boundary, including
the profiled `422` response.

Apply **Liskov substitution** to the completed input. `RouteBinding.bind()`
can return `None` for an omitted explicit DELETE body. Complete the path merge
before assuming a model exists. Inferred routes already have their model.
For equivalent declarations, generation must see equivalent validated fields
and authorization must see the same supplied names. Keep the legacy exceptions
in the tests below.

### 3. Separate declaration checks from route-set checks

**3a. Register one declaration.** Move `EndpointSpec` and the omission
sentinel to `_endpoint.py`.
Re-export the class explicitly from `semblance.api` so strict type checking
recognizes the import. Keep the constructor defaults, callable identity,
`get_spec()` and the shallow list copy from `get_endpoint_specs()`. Resolve
the binding, credential conflicts, generation annotation, selected status and
public response schema before appending. Preserve the distinction between
omission and explicit `None`. An invalid declaration raises `TypeError` with
its method and path.

**3b. Validate the full set.** Reuse `get_duplicate_endpoint_errors` and extract
`_collection_identities` into a function that receives the stateful flag
and specs. Preserve reader identity for `__semblance_spec__` checks.
Derive the OpenAPI path using `compile_path` while retaining the declared
template. Keep the public URL check at request time because an outer router
can shadow the expected reader.

- `as_fastapi()` retains its optional link checks, collection, profile,
  page-table and duplicate checks, with the existing first-error order.
- `cmd_validate` aggregates link, duplicate and collection errors on stderr
  and exits with status 1. Retain the existing collection diagnostic method
  as a thin delegate for stateful builders. Targets exposing only
  `get_endpoint_specs()` still support link and duplicate checks.

### 4. Extract the request preamble and reads

Through step 5b, let the existing handler call each extracted function.
Move its preamble and read helpers to `_execution.py`, passing the existing
limiter and scenario index by reference. Preserve the following order.

1. The profiled route authenticates the matched operation once before FastAPI
   validates the body and resolves dependencies. Observe dependency-bound
   fields during validation, respecting the serving app's overrides.
2. Apply route limits and legacy credential checks. Bind request values.
   For writes, combine direct and dependency-supplied field names and check
   write access before merging explicit path fields. A dependency-only
   field participates in authorization without becoming a simulation input.
3. Resolve the seed, apply mapped errors and scenarios, simulate random
   failures, then await latency. The builder seed takes precedence over
   `seed_from`. Complete all asynchronous work before entering a write lock.
4. Preserve dispatch priority for stored lists, stored item GET and DELETE,
   empty responses, stateful writes and ordinary generation. Retain fixture
   page tokens, hidden-row filtering and generation budgets.

Keep the existing `factory.build_response` entry point. When moving the
call, retarget the spies in `test_http_core.py`,
`test_http_methods.py` and `test_route_signature_security.py`. Keep assertions
about effective seeds, invalid responses and zero generation on denial.

### 5. Make the commit point explicit

**5a. Render the public response.** Extract `_route_response` into
`_responses.py`. Preserve ordinary FastAPI serialization on reads that use it.
For persisted writes, build the response inside the transaction.
Validate the source, apply the selected
projection when configured, encode once and check the exact returned payload.
Preserve aliases, cache headers and the selected success status.

**5b. Commit the record.** Apply **dependency inversion** by supplying the
synchronous renderer to the write coordinator. Test with a renderer that
raises, inspect the real store, then retry with a successful renderer. Keep the
following operations within a single `StatefulStore.lock` acquisition by the
coordinator. Existing store methods can re-enter that lock.

Pass the renderer a `check_public_id` callback for collection writes with
an item reader. Call it with the exposed model and encoded payload before
constructing the HTTP response. The callback uses the matched outer GET to
validate the exposed ID, then checks for collisions under the same lock.
This keeps `APIRoute` and `app.state` out of `_writes.py` and preserves
which error the client receives if several checks would fail.

| Operation | Order to preserve |
| --- | --- |
| Collection POST with a reader | Generate and prepare the ID, check typed identity and duplicates, authorize, render and verify the exposed ID against the matched GET, then append the full record. |
| Item PUT | Generate and bind the ID, read the existing record if present, authorize the replacement, render, then append or update. |
| Item PATCH | Read and authorize the required record before generation. Check ID and protected-field changes, render, then update. |
| Item DELETE | Read and authorize before removal. Return an empty `204` for a stored item. |

Keep these exceptions visible in review.

- A legacy explicit DELETE at `/orders/{order_id:int}` can generate `200`
  and leave the record intact. A legacy item DELETE at `/items/{id}` removes
  the record. A legacy list POST generates a response without storing rows.
- A projection can hide the ID. If it exposes an ID, validate the wire value,
  including its alias and converter, against the outer router's matched reader.
  Test a custom serializer with a call counter and expect one invocation.
- Supplied protected fields and protected fields changed by a replacement
  both require authorization. A denied change (`403`), unusable public ID
  (`422`), duplicate (`409`) or rendering failure (`500`) must preserve the
  prior collection. Check with a subsequent GET and retry the failed write
  with corrected input.

### 6. Assemble FastAPI from the extracted operations

Move route kwargs, exception handlers, middleware, `ProfileRoute` and
`_register_handler` wiring into `_app.py`. Apply **open/closed** design by
selecting the handler for each kind of declaration here. A new route kind
can supply its own handler without modifying the simulation transaction.

Keep user middleware order, handler names, `__signature__` and
`__semblance_spec__`. Keep FastAPI compatibility logic in `_routing.py`,
`_route_signature.py` and `_dependency_body.py`. The generated app owns
`app.state.security`. Vendor adapters use `app.state.security_runtime` and
their existing `SecurityRoute` with vendor-specific errors and verifiers.
Verify mounted overrides, generator teardown, scope enforcement, quota
consumption and audit counts.

### 7. Compose OpenAPI in one place

For generated apps, replace the nested `app.openapi` wrappers with one
installation in `_openapi.py`. Reuse the policy selection and guard helpers.
Apply profile metadata, patch the request schema and required guards, then
render OAuth URLs for the effective mount. Keep the public
`SecurityRuntime.openapi_security()` entry point for standalone apps and
adapters. Discover included routers at schema generation time.

Read the schema directly, through mount A, through mount B and directly
again. Check OAuth URLs, server prefixes, guard alternatives, embedded body
aliases, response projections and statuses. Mount-specific edits must stay
out of the cached base document.

### 8. Decouple tooling and remove migration code

Move field iteration from `_strategy_for_spec` into the binding module.
Expose location, alias, requiredness, annotation and embedding information.
Keep Hypothesis strategies and converter filtering in `property_testing.py`.
Keep `export.py` driven by OpenAPI so plain FastAPI apps still work. Reuse
`prepare_sample` and `fixture_name`. Verify nullable bodies, repeated headers,
reproduction commands, filename collisions and stale fixture removal.

Remove transitional forwarding methods. Extend `test_package_boundaries.py`
to catch imports of the builder from the extracted modules, including via
the package root. Keep both adapters on public core imports. Update the
[architecture overview](architecture.md) with the final owners.

## Verification and rollback

Run this focused suite from the repository root with development dependencies
installed. It passed 152 tests on the baseline.

```bash
python -m pytest -q \
  tests/test_http_methods.py tests/test_route_signatures.py \
  tests/test_route_signature_security.py tests/test_route_signature_tools.py \
  tests/test_stateful_crud.py tests/test_mount_middleware.py \
  tests/test_package_boundaries.py
```

For PR 2, also run `test_http_methods.py` alongside the three route signature
suites in the FastAPI 0.115.0 environment. The existing minimum-version CI job
runs only the three signature suites. For PRs 4 and 5, include simulation,
pagination, rate-limit, factory and security-profile tests. For PRs 6 and 7,
include the shared security protocol and SDK checks. For PR 8, exercise both
forms of `test_endpoint()` and the installed pytest plugin.

The [baseline CI run](https://github.com/eddiethedean/semblance/actions/runs/49121855554)
passed 21 jobs. Compare the candidate's actual jobs, including Windows, both
SDKs, security profiles, lint, package builds, installed consumer typing and
strict documentation. Confirm that the reference still resolves
`semblance.api.EndpointSpec` and that `tests/typing/public_api.py` passes
against the wheels.

If behavior diverges, reproduce it on the same dependency versions with
fresh builders. Revert the affected PR and any dependent changes in reverse
order. Isolate intentional behavior changes in their own fixes. Finish when
the builder delegates registration and serving, all public
[acceptance cases](route_signature_plan.md#release-acceptance) pass, and
each request runs through a single implementation.
