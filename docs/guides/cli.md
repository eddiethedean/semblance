# CLI and configuration

Use the `semblance` command to scaffold a simulator, validate route links, serve the app, and export its schema or sample responses. Run commands from a directory where the target Python module can be imported.

## Command reference

| Command | Result |
|---|---|
| `semblance init --with-config` | Create `app.py` and `semblance.yaml` in the current directory |
| `semblance validate app:api` | Validate route bindings; print `OK` and exit 0 on success |
| `semblance run app:api --port 8000` | Serve a `SemblanceAPI` using Uvicorn |
| `semblance run app:app --reload` | Serve an exported FastAPI instance with automatic reload |
| `semblance export openapi app:api -o openapi.json` | Write the OpenAPI schema |
| `semblance export fixtures app:api --requests requests.json -o fixtures` | Write successful sample responses and `openapi.json` |

Use `semblance --help` or a subcommand's `--help` for the complete argument list.

## Scaffold an app

In a new directory:

```bash
semblance init --with-config
```

The command creates `app.py`, creates or reuses `semblance.yaml`, and prints
a run command. `--with-config` has the short form `-c`. Use `--force` to
replace existing scaffold files. With `--with-config --force`, both files
are written with scaffold defaults.

Install PyYAML with `python -m pip install pyyaml`. The generated app loads
`semblance.yaml` from the directory containing `app.py`. To use this behavior
in an older scaffold, add `from pathlib import Path` and replace
`api = SemblanceAPI(seed=42)` with:

```python
config_path = Path(__file__).with_name("semblance.yaml")
api = SemblanceAPI(config_path=str(config_path))
```

Add `seed: 42` to the YAML to keep the example repeatable. Restart the process
after changing settings. Set `max_generation_attempts: 1` to see the two-result
starter request return HTTP 422.

For other apps, use `SemblanceAPI.from_config()` or an explicit `config_path` as described below.

## Validate before serving

```bash
semblance validate app:api
```

The target must be a `SemblanceAPI`. Successful validation prints `OK`; duplicate method/path registrations or invalid field-link references exit with
status 1. Build the app as a separate smoke check for startup errors such as
an incompatible `page_table` output type. From the directory containing
`app.py`, run `python -c "from app import api; api.as_fastapi()"`.

You can also enable startup checks with `SemblanceAPI(validate_links=True)`.

## Run an app

```bash
semblance run app:api --host 127.0.0.1 --port 8000
```

`app:api` means the `api` object in the importable `app` module. The CLI calls `as_fastapi()` when the target exposes it. You can pass only a module name when it contains exactly one public `SemblanceAPI` or FastAPI instance.

For reload, export a FastAPI instance in your module:

```python
app = api.as_fastapi()
```

Then run:

```bash
semblance run app:app --port 8000 --reload
```

Reload requires the FastAPI instance target; `app:api --reload` is rejected. The [getting-started app](getting-started.md) already exports both objects.

## Export OpenAPI

The base install can export the schema.

```bash
semblance export openapi app:api -o openapi.json
```

**Output:** `Wrote openapi.json`. Omit `-o` to print the schema to stdout. The schema includes request and response models, route metadata, and configured error or rate-limit responses.

To capture live response examples, install the test-client dependencies:

```bash
python -m pip install "httpx2>=2.13" "fastapi>=0.133.0" "starlette>=1.3.1"
semblance export openapi app:api -o openapi.json --examples
```

For legacy explicit routes, the fallback request uses `1` for path
parameters and empty JSON for POST, PUT, or PATCH. For signature-based
routes, the exporter reads examples from OpenAPI and lets FastAPI apply
request defaults. It skips a route when required values are unavailable
or the sampled request fails. Add a `Path(examples=[42])` to supply a
typed path example. Requests that need fixture credentials or a specific
body can use [fixture export with explicit samples](#export-fixtures).
Sampling can advance scenarios or write to in-memory state.

## Export fixtures

Using `app.py` from [Getting started](getting-started.md), install the same test-client dependencies as for live OpenAPI examples and run:

```bash
semblance export fixtures app:api -o fixtures
```

**Output:** `Wrote fixtures to fixtures`. This app produces:

```text
fixtures/
├── openapi.json
└── users_GET.json
```

The contents of `users_GET.json` are:

```json
[
  {"name": "alice", "created_at": "2024-08-22T00:43:29.352128"},
  {"name": "alice", "created_at": "2024-01-10T03:41:40.080943"}
]
```

Files use `{route_id}_{METHOD}.json`; for example, `/users/{id}` becomes `users_id_GET.json`. DELETE routes sampled with HTTP 204 get a `{"status": 204}` fixture marker.
A failed sample removes the previous fixture for that operation and reports
the missing input or the HTTP status on stderr. Other operations continue
exporting.

Pass `--requests requests.json` to supply required inputs or guard headers.
A request file, including an empty mapping, turns off legacy fallback
sampling for the entire export. Explicit routes omitted from the mapping
also lose the fallback of `1` for path parameters and `{}` for write bodies.
Before reusing an output directory, supply required values for every
operation that relies on these fallbacks. A missing value can remove a
previous fixture even when the command exits successfully.

Each key is an uppercase method followed by the path from OpenAPI. A route
declared as `/orders/{id:int}` uses the key `GET /orders/{id}`. The request's
`path`, `query`, and `headers` objects use wire names. Use an array of strings
to send the same header more than once. The `json` property
contains the complete JSON body, including an envelope if the route declares
`Body(embed=True)`.

For a protected request, save the following as **`policy-requests.json`**
in the checkout used for the [policy example](route-signatures.md#operation-policies).

```json
{
  "GET /orders/{order_id}/status": {
    "path": {"order_id": 42},
    "headers": {"X-Order-Key": "fixture-reader"}
  }
}
```

```bash
semblance export fixtures examples.route_signatures.policy_app:simulated_app --requests policy-requests.json -o policy-fixtures
```

The exported order includes `order_id` and `status` after the policy applies
response projection. Use only fixture credentials in request sample files.

The same mapping is accepted by `export_fixtures(app, output_path, requests=...)`.
The exporter fills missing values from documented request examples and
lets validation apply request defaults.

To try an embedded body, save both
[order declaration examples](route-signatures.md#requests-and-responses)
in `orders.py` as directed there. Save this as **`orders-requests.json`**.

```json
{
  "POST /orders": {
    "json": {"item": {"sku": "widget-01"}}
  }
}
```

```bash
semblance export fixtures orders:api --requests orders-requests.json -o order-fixtures
```

This writes `orders_POST.json`, `orders_GET.json`, and `openapi.json` in
`order-fixtures`. The DELETE is skipped and reported on stderr because
its required path parameter was omitted.

## Configuration

Use YAML defaults in **`semblance.yaml`**:

```yaml
seed: 42
list_count: 2
max_generation_attempts: 1000
stateful: false
validate_links: true
validate_responses: true
verbose_errors: false
```

YAML loading requires `python -m pip install pyyaml`. Missing files, unreadable YAML, and missing PyYAML can cause options to fall back to defaults. Load the file explicitly:

```python
from semblance import SemblanceAPI

api = SemblanceAPI(config_path="semblance.yaml")
```

Constructor options override the file even when explicitly set to `False`;
for example, `SemblanceAPI(config_path="semblance.yaml", validate_links=False)`
disables link validation. Omitted boolean options (or `None`) inherit the file's values.

Or use discovery, with optional keyword overrides:

```python
from semblance import SemblanceAPI

api = SemblanceAPI.from_config(list_count=3)
```

Discovery looks in the current directory, then its parent, for `semblance.yaml`, `semblance.yml`, or a `[tool.semblance]` section in `pyproject.toml`. At each location YAML is checked first. A plain `SemblanceAPI()` uses constructor defaults and does not discover files.

The TOML equivalent is:

```toml
[tool.semblance]
seed = 42
list_count = 2
max_generation_attempts = 1000
stateful = false
validate_links = true
validate_responses = true
verbose_errors = false
```

Python 3.11+ includes the standard-library `tomllib` parser used by Semblance.

## Troubleshooting imports

If the CLI reports a missing module, run it from the directory containing that module or install the package containing it. Use an explicit target such as `app:api` when a module exports multiple app objects. See [Troubleshooting](troubleshooting.md#module-attr-not-found).
