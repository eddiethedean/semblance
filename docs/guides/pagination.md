# Pagination

Semblance supports generated offset/limit responses and declared cursor pages. The snippets below extend an app with a `User` output model; see the [runnable pagination example](../examples/pagination.md) for a complete file.

## PageParams

Use `PageParams` as a base for your input model to get `limit` and `offset`:

```python
from semblance import PageParams, PaginatedResponse
from pydantic import BaseModel

class UserListQuery(PageParams, BaseModel):
    name: str = "alice"
```

`PageParams` adds `limit: int = 10` and `offset: int = 0`.

## PaginatedResponse

Use `PaginatedResponse[Model]` as the output type:

```python
@api.get("/users", input=UserListQuery, output=PaginatedResponse[User])
def users():
    pass
```

## Response Shape

Responses include `items`, `total`, `limit`, and `offset`:

```json
{
  "items": [
    {"name": "alice"},
    {"name": "alice"},
    {"name": "alice"}
  ],
  "total": 3,
  "limit": 3,
  "offset": 0
}
```

## Example Request

```bash
curl "http://127.0.0.1:8000/users?name=alice&limit=3&offset=0"
```

## Notes

- `total` is the number of generated items before slicing the response by `offset` and `limit`.
- `PaginatedResponse[T]` generates a pool on each request. For persistent collections, use [stateful GET routes with `list[T]`](stateful-mode.md).

## Generation budget

The default budget is 1,000 model generation attempts per generated list response.
For `PaginatedResponse[T]`, the budget counts `offset + limit` after clamping
`offset` to at least 0 and `limit` to at least 1. For a generated `list[T]`,
it counts the resolved list size. With `filter_by`, Semblance budgets five
attempts per item in the pool to account for candidates that fail the filter.
When a security policy filters generated rows, generation can continue up to
the configured budget to fill the pool with visible rows.

If the planned work exceeds the budget, Semblance returns HTTP 422 with a
message in `detail` before generating items. Reduce the list size, limit, or
offset, or set a positive integer with `SemblanceAPI(max_generation_attempts=...)`
or in [configuration](cli.md#configuration). Stateful GET routes that return
`list[T]` use the collection store, and `PageTable` serves declared pages.

## PageTable and PageSlice

For a declared token → page map (not adapter page-token codecs), pass `page_table=` and use `PageSlice[Model]` or `list[Model]`. `PaginatedResponse` stays offset/limit and is not valid with `page_table`. `None` is the first page. Unknown tokens return 400 `Invalid page token`. Stateful list GET still serves the table when `page_table` is set.

Without a table, Semblance generates a single `PageSlice` as a response model.
If a security policy limits row visibility, Semblance filters the generated
items before projecting or serializing them. It returns a null `next_page_token`
when the page is empty or any row was filtered out. The filtered page must
satisfy the declared response model. If a constraint such as a minimum item
count makes that impossible, the simulator returns HTTP 500. Use `PageTable`
to test navigation through declared pages under a row visibility policy.

Save this cursor example as `pages.py`:

```python
from pydantic import BaseModel
from semblance import PageSlice, PageTable, SemblanceAPI


class User(BaseModel):
    name: str


api = SemblanceAPI()

class TokenQuery(BaseModel):
    page_token: str | None = None

@api.get(
    "/users",
    input=TokenQuery,
    output=PageSlice[User],
    page_table=PageTable(
        pages={None: [{"name": "a"}], "p2": [{"name": "b"}]},
        next_tokens={None: "p2", "p2": None},
    ),
)
def users():
    pass
```

Start the app with `semblance run pages:api --port 8000` and request the declared pages in order. The first returns
`{"items":[{"name":"a"}],"next_page_token":"p2"}`. Follow up with
`GET /users?page_token=p2`. It returns
`{"items":[{"name":"b"}],"next_page_token":null}`, which tells the client to stop.
