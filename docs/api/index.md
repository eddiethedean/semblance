# API reference

The core public API is exported from `semblance`. Use the guides for complete runnable examples; this page summarizes signatures, defaults, and behavior.

## SemblanceAPI

```python
from semblance import SemblanceAPI

api = SemblanceAPI(
    seed=None,
    stateful=None,
    validate_responses=None,
    validate_links=None,
    verbose_errors=None,
    config_path=None,
    list_count=None,
    max_generation_attempts=None,
    security_profile=None,
)
```

| Constructor option | Default | Purpose |
|---|---|---|
| `seed` | `None` | Global generation seed; takes precedence over route `seed_from` |
| `stateful` | `None` | Keep created resources in a process-local store |
| `validate_responses` | `None` | Validate generated responses against output models |
| `validate_links` | `None` | Check field links when building the FastAPI app |
| `verbose_errors` | `None` | Include collection and ID details in stateful 404 responses when concealment is disabled |
| `config_path` | `None` | Load defaults from a configuration file |
| `list_count` | `None` | Default list size; falls back to configuration or 5 |
| `max_generation_attempts` | `None` | Positive budget for a generated list response. Uses the configured value or defaults to 1,000. Over-budget requests return HTTP 422. |
| `security_profile` | `None` | Optional `SecurityProfile` with fixture identities, credentials, and operation policies. See [API security profiles](../guides/security.md). |

For the constructor's boolean options, `None` inherits the configured value or defaults to `False`. Explicit `False` overrides a value loaded via `config_path`.

`SemblanceAPI.from_config(config_path=None, **kwargs)` discovers or loads configuration and applies explicit keyword overrides. See [CLI and configuration](../guides/cli.md#configuration).

See the [generation budget](../guides/pagination.md#generation-budget) for how
list size, offsets, and filtering count toward the limit.

### Register a route

Save the [starter app](../guides/getting-started.md) as `app.py`. Save
the example below beside it as `reference_route.py`. This example reuses
the starter's models and registers the route on its own API instance.

```python
from typing import Annotated

from app import User, UserQuery
from fastapi import Query
from semblance import SemblanceAPI

api = SemblanceAPI()


@api.get("/users", list_count=2)
def users(query: Annotated[UserQuery, Query()]) -> list[User]:
    raise NotImplementedError
```

Check the registration with `semblance validate reference_route:api`.
Semblance infers inputs from FastAPI parameter declarations and the
generated response from the return annotation. The [route signatures guide](../guides/route-signatures.md)
explains supported input sources, empty responses, and migration from explicit models.

| Option | Default | Behavior |
|---|---|---|
| `input` | Inferred from parameters | Explicit Pydantic input model. Use signature inference for FastAPI request markers such as `Query()` or `Body()`. |
| `output` | Inferred from return annotation | Generate a Pydantic model, `list[Model]`, `PaginatedResponse[Model]`, or `PageSlice[Model]`. |
| `response_model` | Inferred from return annotation | Explicit override for the generated response model. Choose either `response_model=` or `output=`. |
| `status_code` | `200` with a body, `204` for legacy empty DELETE | Supported 2xx status. HTTP 205 is unsupported. For a new empty response, use `status_code=204` with `-> None`. |
| `dependencies` | `()` | FastAPI `Depends(...)` or `Security(...)` declarations evaluated before generation. |
| `list_count` | `None` | Fixed count or input field name; otherwise uses the API default |
| `seed_from` | `None` | Input field containing a per-request seed |
| `filter_by` | `None` | Filter generated list items to match the named input field |
| `error_rate` | `0` | Probability of a configured simulated failure |
| `error_codes` | `[404, 500]` | Status choices when error simulation fires |
| `latency_ms`, `jitter_ms` | `0` | Delay and random variation in milliseconds |
| `rate_limit` | `None` | Requests per second for this route and method |
| `bearer_tokens` | `None` | Bearer token allow-list; rejects unmatched tokens with 401 |
| `oauth` | `None` | Accept live access tokens from the specified `OAuthEngine`. Can be combined with static bearer tokens |
| `errors` | `None` | Ordered `ErrorCase` rules on validated input |
| `scenario` | `None` | Ordered `ScenarioStep` statuses; holds the final step |
| `page_table` | `None` | Declared token-to-page mapping |
| `summary`, `description`, `tags` | `None` | OpenAPI documentation metadata |

On stateful writes, supplying `status_code=` or `response_model=` enables
the [stricter identity rules](../guides/stateful-mode.md#ids-and-collection-paths),
including for routes that still declare explicit input models.

DELETE accepts the request and response options above, plus `rate_limit`,
`bearer_tokens`, `oauth`, `errors`, `scenario`, `page_table`, and OpenAPI
metadata. A legacy DELETE with explicit `input=` and omitted `output=`
defaults to an empty 204. A stateless DELETE declared with a response model
defaults to 200. Stateful deletion by ID always sends an empty 204, including
legacy declarations with an explicit output model. New stateful item DELETE
declarations use `status_code=204` with `-> None`.

The decorated handler is a registration placeholder. Duplicate registrations for the same path and method raise an error when building the app.

### Build, inspect, and reset

| Method | Result |
|---|---|
| `api.as_fastapi() -> FastAPI` | Build a FastAPI app with `/docs` and `/openapi.json`. Raises `ValueError` for duplicate routes, incompatible page tables, invalid policy references, or link errors when `validate_links=True`. |
| `api.mount_into(app, path_prefix="/") -> FastAPI` | Build, mount, and return the simulator sub-app. Set dependency overrides on that returned app. With `path_prefix="/mock"`, its docs are at `/mock/docs`. |
| `api.add_middleware(middleware_class, **kwargs) -> None` | Register middleware before building the app. The first registered class is outermost among these middleware. |
| `api.get_endpoint_specs()` | Return a copy of registered endpoint specifications |
| `api.get_spec(path, method)` | Look up a specification, or return `None` |
| `api.clear_store(path=None)` | Clear all stored collections or one collection |

### OAuth simulation

Import `OAuthEngine`, `ClientRegistration`, and `OAuthPolicy` from
`semblance.oauth`. Build an optional FastAPI router with `create_oauth_router`
and configure its paths with `OAuthPaths` from `semblance.oauth_http`.
For a scoped FastAPI dependency, use `require_oauth(router)` from
`semblance.security`. See the [OAuth guide](../guides/oauth.md) for setup.

## Field links

Use links inside `typing.Annotated` on output model fields. Import these types from `semblance`.

| Link | Value source | Guide |
|---|---|---|
| `FromInput(field)` | Named field on validated input | [Binding](../guides/input-output-binding.md#frominput) |
| `DateRangeFrom(start, end)` | Random datetime in an input date range | [Binding](../guides/input-output-binding.md#daterangefrom) |
| `WhenInput(condition_field, condition_value, then_link)` | Inner link when an input condition matches | [Advanced links](../guides/advanced-links.md#wheninput) |
| `ComputedFrom(fields, fn)` | Function of other output fields | [Advanced links](../guides/advanced-links.md#computedfrom) |
| `FromHeader(name)` | Request header | [Request links](../guides/request-links.md#fromheader) |
| `FromCookie(name)` | Request cookie | [Request links](../guides/request-links.md#fromcookie) |
| `FromJsonFixture(path, pointer=..., variant_from=..., variants=..., strict=False)` | Value at a JSON file pointer | [Fixture links](../guides/advanced-links.md#json-fixture-links) |
| `FromNestedFixture(path, pointer, index=..., where=..., strict=False)` | Selected item from a JSON list | [Fixture links](../guides/advanced-links.md#json-fixture-links) |

Unlinked fields are generated by Polyfactory. [Capper semantic types](../guides/realistic-data.md) make those values fit domains such as names, companies, and cities.

## Pagination

| Type | Purpose |
|---|---|
| `PageParams` | Input base model with `limit=10` and `offset=0` |
| `PaginatedResponse[T]` | Response with `items`, `total`, `limit`, and `offset` |
| `PageTable` | Declared pages and next tokens; `None` is the first page |
| `PageSlice[T]` | Response with `items` and `next_page_token` |

`page_table` supports `PageSlice[T]` and `list[T]`; it cannot be combined with `PaginatedResponse[T]`. Unknown tokens return 400. See [Pagination](../guides/pagination.md).

## Errors and scenarios

```python
from semblance import ErrorCase, ScenarioStep

error = ErrorCase(when=lambda query: query.name == "nobody", status=404, detail="Not found")
steps = (ScenarioStep(status=503, detail="Busy"), ScenarioStep(status=200))
```

`ErrorCase` uses the first matching predicate. A non-200 `ScenarioStep` raises an HTTP error; a 200 step continues normal response generation. These errors use FastAPI's `{"detail": ...}` envelope. See [Simulation options](../guides/simulation-options.md).

## Custom links

`register_link(LinkClass)` registers a type implementing `LinkProtocol.resolve(input_data, rng)`. Put an instance in `Annotated` metadata to use it. See [Custom links](../guides/plugins.md).

## Testing helpers

| Import | Purpose |
|---|---|
| `from semblance import test_client` | Wrap a FastAPI app in a test client; requires `httpx2`, FastAPI ≥0.133, and Starlette ≥1.3.1 |
| `from semblance.property_testing import strategy_for_input_model` | Build a Hypothesis strategy from common input field types |
| `from semblance.property_testing import test_endpoint` | Generate requests, check statuses, validate responses, and apply invariants |

`test_endpoint(client, method, path, input_strategy, output_model, path_params=None, validate_response=True, invariants=())` runs the property test immediately. Each invariant receives `(input_model_instance, response_body)`. Use `test_endpoint(client, spec=spec, input_strategy=...)` to test the
declared wire inputs, exact success status, and public response schema of
a spec returned by `api.get_spec()`. The strategy is optional in spec mode.
Spec-mode invariants receive the wire request mapping and decoded response.
Property testing requires `hypothesis`. Spec response validation also
requires `jsonschema`. See [Testing](../guides/testing.md) for runnable examples.

## Adapter packages

The independently versioned `semblance-foundry` and `semblance-databricks` packages expose their own mock builders, fixtures, and compatibility manifests. See the [adapter Python reference](adapters.md) and the [Foundry](../guides/foundry.md) and [Databricks](../guides/databricks.md) guides.

## Export helpers

Import `export_openapi` and `export_fixtures` from `semblance.export`.

| Signature | Result |
|---|---|
| `export_openapi(app, include_examples=False)` | Return the OpenAPI schema as a dictionary. Setting `include_examples=True` calls routes to capture successful examples. |
| `export_fixtures(app, output_path, *, requests=None)` | Write the schema and successful response fixtures. Pass wire request samples keyed by uppercase method and OpenAPI path. Returns `None`. |

Response sampling requires the optional test client. Missing dependencies
can raise an import-time `RuntimeError` when loading that client. See
[CLI export](../guides/cli.md#export-openapi) for installation and sampling
limitations.

## Python signatures

These signatures and defaults come from the Python source. The examples in
[Getting started](../guides/getting-started.md), [Testing](../guides/testing.md),
and the [example catalog](../examples/README.md) show the APIs in use. See
[OAuth and security](security.md) for the two security configuration types
exported from `semblance`.

::: semblance.api.SemblanceAPI

::: semblance.api.EndpointSpec

::: semblance.config.SemblanceConfig

::: semblance.config.load_config

::: semblance.links.FromInput

::: semblance.links.DateRangeFrom

::: semblance.links.WhenInput

::: semblance.links.ComputedFrom

::: semblance.links.FromHeader

::: semblance.links.FromCookie

::: semblance.links.FromJsonFixture

::: semblance.links.FromNestedFixture

::: semblance.pagination.PageParams

::: semblance.pagination.PaginatedResponse

::: semblance.pagination.PageTable

::: semblance.pagination.PageSlice

::: semblance.errors.ErrorCase

::: semblance.errors.ScenarioStep

::: semblance.plugins.LinkProtocol

::: semblance.plugins.register_link

::: semblance.plugins.get_registered_links

::: semblance.plugins.is_registered

::: semblance.testing.test_client

::: semblance.property_testing.strategy_for_input_model

::: semblance.property_testing.test_endpoint

::: semblance.export.export_openapi

::: semblance.export.export_fixtures
