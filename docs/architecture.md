# Architecture

Semblance has three independently released packages. Core builds routes from
Pydantic contracts and generates responses. Foundry and Databricks own their
FastAPI routers, fixture models, and vendor-shaped errors. The adapters share
core OAuth and security infrastructure while keeping their own HTTP contracts.

## Core request lifecycle

1. The decorator records the route and model types. `as_fastapi()` builds
   the actual handlers, registers the routes, and exposes their OpenAPI schema.
2. FastAPI and Semblance prepare the input from query, body, and path fields.
   Route controls can apply credential checks, latency, failure injection,
   or rate limits. Security profiles can also apply operation and resource
   rules and record the decision.
3. A stateful route can read or change a stored collection. A generated
   response resolves links from request data, fixtures, and other fields,
   then uses Polyfactory to fill the remaining values.
4. The handler returns the response under the configured validation and
   projection rules.

Core uses the decorated callable as a registration point. Its body can be
empty because the models and options describe what the handler generates.
Vendor adapters use native handlers for contracts such as Databricks run
transitions and Foundry relationship traversal.

## Lifecycle and extension points

| State or contract | Owner |
|---|---|
| Route specs, stateful store, scenario position, route rate limiter | A `SemblanceAPI` instance |
| Adapter fixture graph or workspace, lifecycle clocks | A `FoundryMock` or `DatabricksMock` instance |
| Credential grants and challenges | The issuer and the security runtime for that simulator |
| Parsed core JSON fixture files and custom link registration | The Python process |
| Vendor operations, support levels, and contract test references | The adapter compatibility manifest |

Reuse a builder when requests should share state. Construct a new builder or
mock when a test needs fresh scenarios, quotas, and fixture state. For app
composition, use [mount_into](api/index.md#build-inspect-and-reset); for field
generation, use [custom links](guides/plugins.md). See
[running in CI](guides/running-in-ci.md) for runtime boundaries.
