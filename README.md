# <img src="https://raw.githubusercontent.com/eddiethedean/semblance/c13ef302963ebb13108de23c17ce28ec86fe0f8f/docs/assets/semblance-mark.svg" alt="" width="28" height="28">&nbsp;Semblance

[![CI](https://github.com/eddiethedean/semblance/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/eddiethedean/semblance/actions/workflows/ci.yml) [![PyPI version](https://img.shields.io/pypi/v/semblance.svg)](https://pypi.org/project/semblance/) [![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue.svg)](https://github.com/eddiethedean/semblance/blob/main/pyproject.toml)

**Build a REST API simulator with typed route signatures and Pydantic models.**

Semblance turns schemas into a FastAPI app. Bind responses to request data, generate repeatable fixtures, and simulate failures while developing and testing API clients.

[Documentation](https://semblance.readthedocs.io/en/latest/) · [Route signatures](https://semblance.readthedocs.io/en/latest/guides/route-signatures/) · [Examples](#examples) · [API security profiles](https://semblance.readthedocs.io/en/latest/guides/security/)

## Choose a package

Install `semblance` to build a simulator from your own Pydantic models. Install a separate adapter when your client expects an existing vendor API.

| Package | Version | Coverage | Install |
| --- | --- | --- | --- |
| [semblance-foundry](https://pypi.org/project/semblance-foundry/) | `0.4.1` | Ontology reads, query policies, and Multipass OAuth | `pip install semblance-foundry` |
| [semblance-databricks](https://pypi.org/project/semblance-databricks/) | `0.5.1` | Selected workspace REST operations, workspace ACLs, and OAuth | `pip install semblance-databricks` |

Both adapters are unofficial, independently versioned test doubles. The versions above require `semblance>=0.12.0,<1.0`. A standard install includes the adapter CLI. Add the `[test]` extra to use the in-process test client, for example `pip install "semblance-foundry[test]"`. See the [Foundry guide](https://semblance.readthedocs.io/en/latest/guides/foundry/) or [Databricks guide](https://semblance.readthedocs.io/en/latest/guides/databricks/) for supported operations and authentication modes.

## Quick start

Semblance **0.13.0** requires **Python 3.11+**. Installing Semblance also installs FastAPI, Pydantic, Polyfactory, and Uvicorn. On Python 3.10, use `pip install "semblance<0.10"`.

```bash
python -m pip install semblance
```

For environment setup, see [Install Semblance](https://semblance.readthedocs.io/en/latest/guides/installation/). Save this as **`app.py`**:

```python
from datetime import date, datetime
from typing import Annotated

from fastapi import Query
from pydantic import BaseModel, Field
from semblance import DateRangeFrom, FromInput, SemblanceAPI


class UserQuery(BaseModel):
    name: str = "alice"
    limit: int = Field(default=2, ge=1, le=50)
    start_date: date = date(2024, 1, 1)
    end_date: date = date(2024, 12, 31)


class User(BaseModel):
    name: Annotated[str, FromInput("name")]
    created_at: Annotated[datetime, DateRangeFrom("start_date", "end_date")]


api = SemblanceAPI(seed=42)


@api.get("/users", list_count="limit")
def users(query: Annotated[UserQuery, Query()]) -> list[User]:
    raise NotImplementedError


app = api.as_fastapi()
```

Start the simulator:

```bash
semblance run app:api --port 8000
```

**Input — in another terminal:**

```bash
curl "http://127.0.0.1:8000/users?name=alice"
```

**Output — `200 OK`:**

```json
[
  {"name": "alice", "created_at": "2024-08-22T00:43:29.352128"},
  {"name": "alice", "created_at": "2024-01-10T03:41:40.080943"}
]
```

Change `name`, `start_date`, or `end_date` in the query to change the response. Use `?limit=3` for three results. Values outside 1–50 return HTTP 422. Explore the interactive API docs at [localhost:8000/docs](http://127.0.0.1:8000/docs) or fetch the schema at `/openapi.json`. You can also serve the exported app with `uvicorn app:app --reload`.

## How it works

1. **Describe the request.** FastAPI validates the typed query, path, and body parameters in the function signature. Here, `Query()` exposes the fields of `UserQuery` as query parameters.
2. **Describe the response.** The return annotation defines the response shape. Polyfactory generates fields; `Annotated` links supply values from inputs, other fields, headers, cookies, or JSON fixtures.
3. **Choose the behavior.** Route options control list size, pagination, errors, timing, and authentication. A fixed seed makes generated data repeatable.

In the quick start, `FromInput("name")` copies the requested name and `DateRangeFrom(...)` generates timestamps within the requested range. The function body is a registration placeholder; Semblance ignores it and generates the response from the models.

Use the same pattern for GET, POST, PUT, PATCH, and DELETE. Set `status_code=204` and use `-> None` for a new empty response. Explicit `input=` and `output=` declarations remain supported. See the [route signatures guide](https://semblance.readthedocs.io/en/latest/guides/route-signatures/) for examples and migration rules.

Generated lists have a default budget of 1,000 model generation attempts per response. Requests over that budget return HTTP 422. See the [pagination guide](https://semblance.readthedocs.io/en/latest/guides/pagination/#generation-budget) for how offsets and filters count toward the budget and how to configure it.

## Test without a server

Install the test dependencies:

```bash
python -m pip install pytest "httpx2>=2.13" "fastapi>=0.133.0" "starlette>=1.3.1"
```

Save this beside `app.py` as **`test_app.py`**:

```python
from datetime import datetime

from app import app
from semblance import test_client as make_test_client


def test_users():
    with make_test_client(app) as client:
        response = client.get("/users", params={"name": "testuser"})

    assert response.status_code == 200
    users = response.json()
    assert len(users) == 2
    assert all(user["name"] == "testuser" for user in users)
    assert all(
        datetime(2024, 1, 1)
        <= datetime.fromisoformat(user["created_at"])
        < datetime(2025, 1, 1)
        for user in users
    )
```

The input is `GET /users?name=testuser`. The test client calls the app in process and receives **`200 OK`** with:

```json
[
  {"name": "testuser", "created_at": "2024-08-22T00:43:29.352128"},
  {"name": "testuser", "created_at": "2024-01-10T03:41:40.080943"}
]
```

Run `python -m pytest -q test_app.py`. The result is `1 passed` (timing varies).
See the [testing guide](https://semblance.readthedocs.io/en/latest/guides/testing/)
for property-based tests.

To let callers choose the generation seed, replace the `api = SemblanceAPI(seed=42)`
line and the `/users` declaration with this block. Keep the model definitions
and the final `app = api.as_fastapi()` line. A global seed takes precedence
over `seed_from`, so this version creates the API without a global seed.

```python
class SeededUserQuery(UserQuery):
    seed: int


api = SemblanceAPI()


@api.get("/users", list_count="limit", seed_from="seed")
def users(query: Annotated[SeededUserQuery, Query()]) -> list[User]:
    raise NotImplementedError
```

Repeat `GET /users?seed=42` for the same response, or change the seed for
different generated timestamps. The seed is a required query parameter.
In `test_app.py`, replace the request line with the one below and rerun
`python -m pytest -q test_app.py`.

```python
response = client.get("/users", params={"name": "testuser", "seed": 42})
```

## Examples

Use the [example catalog](https://semblance.readthedocs.io/en/latest/examples/)
for runnable apps, requests, expected responses, and setup. Continue with
[retry and recovery](https://semblance.readthedocs.io/en/latest/guides/simulation-options/#scenario-steps),
[realistic data](https://semblance.readthedocs.io/en/latest/guides/realistic-data/),
[OAuth](https://semblance.readthedocs.io/en/latest/guides/oauth/), or
[security profiles](https://semblance.readthedocs.io/en/latest/guides/security/).

## Documentation

Start with [Getting started](https://semblance.readthedocs.io/en/latest/guides/getting-started/) or choose a guide:

- **Models and links:** [Input and output binding](https://semblance.readthedocs.io/en/latest/guides/input-output-binding/), [advanced links](https://semblance.readthedocs.io/en/latest/guides/advanced-links/), [request links](https://semblance.readthedocs.io/en/latest/guides/request-links/), and [plugins](https://semblance.readthedocs.io/en/latest/guides/plugins/).
- **Behavior:** [Pagination](https://semblance.readthedocs.io/en/latest/guides/pagination/), [stateful mode](https://semblance.readthedocs.io/en/latest/guides/stateful-mode/), and [simulation options](https://semblance.readthedocs.io/en/latest/guides/simulation-options/).
- **Testing and reference:** [Testing](https://semblance.readthedocs.io/en/latest/guides/testing/), [cookbook](https://semblance.readthedocs.io/en/latest/guides/cookbook/), [troubleshooting](https://semblance.readthedocs.io/en/latest/guides/troubleshooting/), and [API reference](https://semblance.readthedocs.io/en/latest/api/).
- **Project direction:** [Roadmap](https://semblance.readthedocs.io/en/latest/roadmap/), [Upgrade guide](https://semblance.readthedocs.io/en/latest/upgrading/), and [changelog](https://github.com/eddiethedean/semblance/blob/main/CHANGELOG.md).

## Development

Set up all three packages from a clean clone:

```bash
git clone https://github.com/eddiethedean/semblance.git
cd semblance
python -m venv .venv
source .venv/bin/activate
# Windows: .venv\Scripts\activate
pip install -e ".[dev]"
pip install -e "packages/semblance-foundry[dev]"
pip install -e "packages/semblance-databricks[dev]"

pytest tests/ -v -m "not sdk"
pytest packages/semblance-foundry/tests -v -m "not sdk"
pytest packages/semblance-databricks/tests -v -m "not sdk"
```

See [CONTRIBUTING.md](https://github.com/eddiethedean/semblance/blob/main/CONTRIBUTING.md) for lint, type, security, and documentation checks. Report vulnerabilities through the process in [SECURITY.md](https://github.com/eddiethedean/semblance/blob/main/SECURITY.md).

## License

[MIT](https://github.com/eddiethedean/semblance/blob/main/LICENSE.md).
