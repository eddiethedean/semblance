# Phase 0.13 — Route models from function signatures

**Target release:** `semblance` 0.13.0 (`v0.13.0`).
**Status:** Planned.

Declare a Semblance route with one Pydantic input parameter and a return
annotation. The decorator still carries route options such as `oauth=`. An
order status simulation could use this declaration with its own models and an
issuer configured as shown in the [OAuth guide](guides/oauth.md).

```python
@api.get("/order-status", oauth=issuer)
def order_status(query: OrderQuery) -> OrderStatus:
    raise NotImplementedError
```

Semblance reads the signature when it registers the route. Its generated handler
validates the request, checks the configured OAuth issuer, and generates an
`OrderStatus`, including any `FromInput` bindings. The decorated function is a
registration placeholder. The `raise` makes the example type-check and gives a
clear error if someone calls the placeholder directly.

## Public contract

| Registration | Input | Output |
|---|---|---|
| GET, POST, PUT, PATCH | Use explicit `input=` when supplied. Otherwise infer from the parameter annotation. | Use explicit `output=` when supplied. Otherwise infer from the return annotation. |
| DELETE with explicit `input=` | Use the supplied model. | Use explicit `output=` when supplied. Omitting it keeps the existing no-body behavior, regardless of the placeholder's return annotation. |
| DELETE with inferred input | Infer from the parameter annotation. | Use explicit `output=` when supplied. Otherwise require a supported return annotation, with `-> None` selecting the no-body behavior. |

- Infer input from exactly one named parameter annotated with a concrete Pydantic
  `BaseModel` subclass. Accept positional-or-keyword and keyword-only parameters
  without defaults. Use an explicit empty input model for routes with no request
  fields. The parameter name is a local name and does not wrap request data.
- GET uses the model's fields as query parameters. POST, PUT, and PATCH use the
  JSON body. DELETE retains its optional body and path-field merge rules. All
  methods keep the existing path-field handling and precedence.
- Support the output shapes already available to the method, including a model,
  `list[Model]`, `PaginatedResponse[Model]`, and `PageSlice[Model]` where applicable.
  Keep existing validation for options such as `page_table`. Explicit `output=None`
  and inferred `-> None` select the same DELETE behavior. Stateful deletion keeps
  its existing `204` response when it removes a stored resource.
- Support runtime annotations and module-level names that can be resolved at
  registration, including `from __future__ import annotations` and quoted model
  references. Use explicit arguments for names that are only available in a
  local scope or for models declared after the decorator runs.
- For an inferred input, reject untyped parameters, extra parameters, positional-only
  parameters, variadics, defaults, raw scalar types, unions, and FastAPI markers
  such as `Query()`, `Body()`, and `Depends()`. For an inferred output, reject
  missing or unsupported return annotations, including unions and `None` outside
  DELETE. Pydantic field metadata such as `Annotated[str, FromInput("order_id")]`
  continues to work inside a model.
- Keep signature inference in the core decorators. Native FastAPI handler
  execution, dependency injection, and changes to the Foundry and Databricks
  routers are outside this phase. Keep both declaration styles documented and
  supported.

## Implementation order

1. **Resolve models at registration.** Give the five decorators a private sentinel
   for omitted models so explicit `output=None` is distinguishable from omission.
   Centralize inference in the shared registration path, before appending the
   `EndpointSpec`. Resolve only the annotations needed for inference, in the
   declaring function's namespace. Fully explicit routes and legacy DELETE routes
   take the existing registration path without inspecting annotations. Raise a
   `TypeError` that names the HTTP method, path, and offending parameter or return
   annotation and points to the corresponding explicit keyword.
2. **Reuse the generated handlers.** Store the resolved models in the existing
   `EndpointSpec` fields. Route generation, `mount_into()`, OAuth and the 0.12
   security profiles, stateful CRUD, pagination, links, and response validation
   should all consume the same spec. Preserve the function and its name for
   existing inspection and documentation tooling. Type the decorators so the
   returned function retains its parameter and return types for downstream users.
3. **Update guides and examples.** Add the inferred order-status route to the
   API reference and OAuth guide alongside the explicit form. Include a runnable
   local example that starts the app, obtains a token with `httpx2`, and calls the
   protected GET. Document mixed forms, DELETE behavior, registration errors,
   and how to use explicit keywords with unresolved annotations.

## Release acceptance

| Check | Expected result |
|---|---|
| Equivalent registrations | Inferred and explicit routes yield equivalent endpoint specs, successful responses, Pydantic validation errors, and OpenAPI request and response schemas. Compare GET query and path input, POST/PUT/PATCH JSON, DELETE with and without a generated body, list and pagination outputs, and stateful CRUD. |
| OAuth and security | A protected inferred route returns `401` without a token and `200` with a valid token. The generated response carries the requested order ID through `FromInput`. Configured 0.12 policies apply identically in both forms. |
| Registration failures | Missing, unresolved, ambiguous, and unsupported annotations fail during registration with a specific error and leave no partial endpoint spec. Verify module-level postponed annotations, both mixed declaration forms where supported, explicit routes with irrelevant annotations, and legacy DELETE with an annotated placeholder. |
| Tools and types | `get_spec()`, `semblance validate`, and the pytest plugin see the same resolved models. Verify the mounted route as well as `as_fastapi()`. Run the installed-wheel type checks to show that decorating an annotated function preserves its callable signature. |
| Documentation and packaging | Run the executable docs example, strict MkDocs build, Ruff, mypy, the core and adapter CI suites, and wheel/sdist validation. Record the additive syntax in the core changelog and publish the core release. |
