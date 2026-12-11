# Cookbook

Short recipes for common tasks. Each links to the full guide or example.

These snippets extend an existing app and its models. For a complete first app, follow [Getting started](getting-started.md); for semantic names and emails, use [Capper](realistic-data.md).

## Pagination

Use `PageParams` in your input model and `PaginatedResponse[Model]` as the output type:

```python
from semblance import PageParams, PaginatedResponse

class UserListQuery(PageParams, BaseModel):
    name: str = "alice"

@api.get("/users", input=UserListQuery, output=PaginatedResponse[User])
def users():
    pass
```

See [Pagination](pagination.md) and the [pagination example](../examples/pagination.md).

## Stateful CRUD

Use the [complete stateful app](stateful-mode.md#a-complete-crud-api) to
bind IDs from requests and make PUT, PATCH, and DELETE target a known record.
The [worked sequence](../examples/stateful_crud.md) creates two records, then
updates and deletes just one.

## Request links (headers and cookies)

Bind output fields to the current request:

```python
from semblance import FromHeader, FromCookie

class Out(BaseModel):
    request_id: Annotated[str, FromHeader("X-Request-Id")]
    session: Annotated[str, FromCookie("session_id")]
```

See [Request Links](request-links.md) and the [request links example](../examples/request_links.md).

## Rate limiting

Return 429 when the endpoint is hit too often:

```python
@api.get("/users", input=Query, output=list[User], rate_limit=10)
def users():
    pass
```

See [Simulation Options](simulation-options.md).

## Property-based testing

Use Hypothesis with Semblance’s helpers to generate inputs and assert on responses:

```python
from semblance.property_testing import strategy_for_input_model, test_endpoint as check_endpoint

def test_users():
    check_endpoint(
        client,
        "GET",
        "/users",
        strategy_for_input_model(UserQuery),
        list[User],
    )
```

See [Testing](testing.md).

## Query and path validation (Pydantic)

Input models already validate query, path, and body. Use `Field` for required values, enums/`Literal`, and patterns. Failures are 422. Use `ErrorCase` when you want a different status after the model validates.

```python
from typing import Literal
from pydantic import BaseModel, Field

class UserQuery(BaseModel):
    name: str
    status: Literal["active", "disabled"] = "active"
    page_token: str | None = Field(default=None, pattern=r"^[a-z0-9]*$")
```

See [Input and Output Binding](input-output-binding.md) and [Simulation Options](simulation-options.md).


## Mount the simulator inside FastAPI

Append this to the [starter app](getting-started.md) after its route
registration:

```python
from fastapi import FastAPI

parent = FastAPI()
api.mount_into(parent, path_prefix="/mock")
```

Run `python -m uvicorn app:parent --port 8000`. Request
`http://127.0.0.1:8000/mock/users?name=alice`. The simulator's interactive
docs are at `/mock/docs`.
