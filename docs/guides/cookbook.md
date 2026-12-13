# Cookbook

Short recipes for common tasks. Each links to the full guide or example.

These snippets extend an existing app and its models. For a complete first app, follow [Getting started](getting-started.md); for semantic names and emails, use [Capper](realistic-data.md).

## Pagination

In the [starter app](getting-started.md), replace the `/users` declaration
with the following block. Keep its imports, models, and API instance.
`PageParams` adds `offset`, and putting `UserQuery` first keeps its
`limit` constraints and the fields used to generate each user.

```python
from semblance import PageParams, PaginatedResponse


class UserListQuery(UserQuery, PageParams):
    pass


@api.get("/users")
def users(query: Annotated[UserListQuery, Query()]) -> PaginatedResponse[User]:
    raise NotImplementedError
```

Try `GET /users?limit=1&offset=1`. The response has one user in `items`
and includes `total`, `limit`, and `offset`.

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

In the [starter app](getting-started.md), replace the `/users` declaration
with this version. It keeps the typed query model and the `limit` parameter.

```python
@api.get("/users", list_count="limit", rate_limit=10)
def users(query: Annotated[UserQuery, Query()]) -> list[User]:
    raise NotImplementedError
```

The route allows ten requests per second. Additional requests within that
window receive HTTP 429.
See [Simulation Options](simulation-options.md).

## Property-based testing

Use the [starter app](getting-started.md) without the rate limit for this
recipe. Install the [test dependencies](testing.md#install-the-test-dependencies)
and run `python -m pip install hypothesis jsonschema`. Save this as
`test_user_contract.py` beside `app.py`.

```python
from app import api, app
from semblance import test_client as make_test_client
from semblance.property_testing import test_endpoint as check_endpoint


def test_user_contract() -> None:
    spec = api.get_spec("/users", "GET")
    assert spec is not None
    with make_test_client(app) as client:
        check_endpoint(client, spec=spec)
```

Run `python -m pytest -q test_user_contract.py`. The helper generates query
values using the route's declared constraints, including the bounds on
`limit`, and checks the status and response schema.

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
