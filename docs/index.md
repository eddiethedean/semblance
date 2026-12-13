# Semblance

**Build a REST API simulator with typed route signatures and Pydantic models.**

Semblance turns request and response schemas into a running FastAPI app. Bind response fields to request data, generate realistic values, keep state across requests, and exercise a client's retry behavior without writing endpoint logic.

[Get started](guides/getting-started.md){ .md-button .md-button--primary }
[Explore the examples](examples/README.md){ .md-button }

## A working API in one file

Semblance **0.13.0** requires **Python 3.11+**. Installing Semblance also installs FastAPI, Pydantic, Polyfactory, and Uvicorn. On Python 3.10, use `pip install "semblance<0.10"`.

```bash
python -m pip install semblance
```

For a clean environment, follow [Install Semblance](guides/installation.md). Save this as `app.py`:

```python
{% include-markdown "../examples/quickstart/app.py" %}
```

Start the API:

```bash
semblance run app:api --port 8000
```

In another terminal, send a request:

```bash
curl "http://127.0.0.1:8000/users?name=alice"
```

The response is **`200 OK`**:

```json
[
  {"name": "alice", "created_at": "2024-08-22T00:43:29.352128"},
  {"name": "alice", "created_at": "2024-01-10T03:41:40.080943"}
]
```

Open [localhost:8000/docs](http://127.0.0.1:8000/docs) to try the API interactively. FastAPI serves the generated schema at `/openapi.json`.

## How responses are built

1. FastAPI validates the **typed parameters** in the declaration. Here, `Query()` exposes the fields of `UserQuery` as query parameters.
2. The **return annotation** defines the response shape. Polyfactory generates fields, and `Annotated` links supply values from requests, other output fields, or fixtures.
3. **Route options** control list size, pagination, errors, timing, and authentication.

Try `/users?limit=3` for three results. Values outside 1–50 return HTTP 422.

The decorated function registers the route. Its body is a placeholder; Semblance generates responses from the models and route options.

## Choose your next step

| You want to… | Start here |
|---|---|
| Build your first simulator | [Getting started](guides/getting-started.md) |
| Declare typed parameters and responses | [Route signatures](guides/route-signatures.md) |
| Generate names, emails, companies, and cities | [Realistic data with Capper](guides/realistic-data.md) |
| Bind responses to inputs or other fields | [Input and output binding](guides/input-output-binding.md), [advanced links](guides/advanced-links.md) |
| Keep created resources between requests | [Stateful mode](guides/stateful-mode.md) |
| Test retries, errors, latency, or rate limits | [Simulation options](guides/simulation-options.md) |
| Issue local OAuth tokens or test browser sign-in | [OAuth simulation](guides/oauth.md), [custom provider example](examples/custom_oauth_provider.md) |
| Test fixture identities, permissions, and field visibility | [API security profiles](guides/security.md) |
| Test this app without starting a server | [Testing](guides/testing.md) |
| Browse working requests and responses | [Examples](examples/README.md) |
| Look up an option | [API reference](api/index.md), [CLI](guides/cli.md) |

## Adapter packages

Install adapters separately when your client expects a particular external API. Each adapter documents its supported operations and limitations.

| Package | Simulated API | Guide |
|---|---|---|
| `semblance-foundry` | Selected Foundry API v2 ontology operations and Multipass OAuth | [Foundry adapter](guides/foundry.md) |
| `semblance-databricks` | Selected Databricks workspace REST operations and workspace OAuth | [Databricks adapter](guides/databricks.md) |

## Project resources

[Supported versions](support.md) · [Upgrade guide](upgrading.md) · [Source code](https://github.com/eddiethedean/semblance) · [Changelog](https://github.com/eddiethedean/semblance/blob/main/CHANGELOG.md) · [Contributing](https://github.com/eddiethedean/semblance/blob/main/CONTRIBUTING.md) · [Report an issue](https://github.com/eddiethedean/semblance/issues)
