# Architecture

Semblance has three independently released packages. Core builds routes from
Pydantic contracts and generates responses. Foundry and Databricks own their
FastAPI routers, fixture models, and vendor-shaped errors. The adapters share
core OAuth and security infrastructure while keeping their own HTTP contracts.

## Core request lifecycle

1. The decorator compiles one `EndpointSpec`. `as_fastapi()` checks the
   route set and builds an app with the generated handlers.
2. For a profiled operation, the app checks access before FastAPI resolves
   dependencies and validates inputs. Semblance tracks which fields the caller
   supplied, binds explicit or inferred input models, and applies simulation
   rules such as configured errors, scenarios and latency.
3. The handler reads stored records or generates a response. Generation
   resolves links from request data, fixtures and other fields, then uses
   Polyfactory to fill the remaining values.
4. Response rendering validates and projects the output as configured.
   Stateful writes render and check the response under the store lock before
   committing the full record.

Core uses the decorated callable as a registration point. Its body can be
empty because the models and options describe what the handler generates.
Vendor adapters use native handlers for contracts such as Databricks run
transitions and Foundry relationship traversal.

## Core modules

| Module | Responsibility |
|---|---|
| `api.py` | Public builder, configuration and ownership of simulation state |
| `_endpoint.py`, `_registration.py` | Endpoint specs, declaration checks and response contracts |
| `_route_signature.py`, `_path_input.py` | FastAPI input binding, sampling metadata and validation with URL fields |
| `_app.py`, `_execution.py` | FastAPI assembly, request preparation, reads and generation |
| `_collections.py`, `_writes.py`, `_responses.py` | Item identity, locked mutations and response rendering |
| `_openapi.py` | Request and policy documentation with mount-specific OAuth URLs |

The app connects these operations through specs and request-local functions.
The CLI and app builder share route validation. Property tests consume
binding metadata, and fixture export continues to support regular FastAPI
apps through OpenAPI.

## Lifecycle and extension points

| State or contract | Owner |
|---|---|
| Route specs, stateful store, scenario position, route rate limiter | A `SemblanceAPI` instance |
| Adapter fixture graph or workspace, lifecycle clocks | A `FoundryMock` or `DatabricksMock` instance |
| Core security runtime, audit history, dependency overrides and OpenAPI cache | Each app built by `as_fastapi()` |
| Verified security context and supplied fields | The current request |
| OAuth grants and challenges | The configured issuer |
| Parsed core JSON fixture files and custom link registration | The Python process |
| Vendor operations, support levels, and contract test references | The adapter compatibility manifest |

Reuse a builder when apps should share its collections, scenarios and route
rate limits. Each build creates fresh app security state and overrides.
Construct a new adapter mock for fresh adapter fixture and security state. For app
composition, use [mount_into](api/index.md#build-inspect-and-reset); for field
generation, use [custom links](guides/plugins.md). See
[running in CI](guides/running-in-ci.md) for runtime boundaries.
