# semblance-databricks

**Unofficial** local HTTP simulation of selected [Databricks workspace REST](https://docs.databricks.com/api/workspace/) operations (clusters, jobs, warehouses, secrets metadata, DBFS stubs, permissions, SQL statements).

This package is **not affiliated with, endorsed by, or equivalent to Databricks**. It does not run Spark, jobs, or SQL engines. It is a test double for client development and CI.

Verified against public workspace REST documentation dated **2026-08-19**. See `compatibility.yaml` (also served at `/.well-known/semblance-databricks-compat.json`).

Version 0.5.0 requires Python 3.11+ and `semblance>=0.12.0,<1.0`. On Python 3.10, use `semblance-databricks<0.2` with `semblance<0.10`.

## Install

```bash
pip install "semblance-databricks[test]"
```

The `[test]` extra installs the in-process HTTP client used in the quick start.
For CLI-only use, `pip install semblance-databricks` is enough.

To use the latest source on `main`, install core and the adapter from a clone of this repository:

```bash
pip install -e ".[dev]"
pip install -e "packages/semblance-databricks[dev]"
```

To run the SDK compatibility tests from the repository root, add the `[sdk]`
extra to the editable adapter install.

```bash
python -m pip install -e "packages/semblance-databricks[dev,sdk]"
python -m pytest packages/semblance-databricks/tests/compat -m sdk
```

CI tests `databricks-sdk==0.57.0` against a local mock, including OAuth client credentials and browser authorization. See the [Databricks guide](https://semblance.readthedocs.io/en/latest/guides/databricks/) for the supported token flows.

## Quick start (HTTP)

```python
from semblance_databricks import DatabricksMock, DatabricksMockConfig
from semblance_databricks.testing import databricks_test_client

dbx = DatabricksMock(DatabricksMockConfig(seed=42, auth="optional"))
dbx.load_bundled_fixture()
client = databricks_test_client(dbx)

r = client.get("/api/2.1/clusters/list?page_size=2")
assert r.status_code == 200
```

CLI:

```bash
semblance-databricks fixture init --output databricks.yaml
semblance-databricks validate databricks.yaml
semblance-databricks operations
semblance-databricks serve --fixture databricks.yaml --port 8766
# or: semblance-databricks serve   # bundled acme fixture
```

`SEMBLANCE_DATABRICKS_HOST` sets the server bind-address default. See the [Python SDK quick start](https://semblance.readthedocs.io/en/latest/guides/databricks/#point-a-python-sdk-client-at-the-mock) for the client URL and fixture credentials.

## JSON request bodies

Routes that parse JSON require `Content-Type: application/json`. Use
`json=...` with the test client to set the header automatically. The default
body limit is 8 MiB and can be changed with
`DatabricksMockConfig(max_json_body_bytes=...)`. Oversized bodies return HTTP 413
and unsupported or missing content types on these routes return HTTP 415.
Bodyless warehouse deletion can omit the header. See the [Databricks guide](https://semblance.readthedocs.io/en/latest/guides/databricks/#json-request-bodies).

## Auth modes

- `disabled` — ignore `Authorization`
- `optional` (default) — missing token is OK; malformed `Bearer` values return 401
- `strict` — accept configured static tokens and active workspace OAuth access tokens with the `all-apis` scope

Authentication errors never echo credentials. Set `oauth_clients` to enable local
workspace OAuth. Confidential clients with a secret can use client credentials;
public or confidential clients with registered `redirect_uris` can use browser
authorization with PKCE and `offline_access` refresh tokens. Strict auth accepts
active access tokens until they expire.

HTTP Basic uses raw Latin-1 credentials by default, matching the pinned Python
SDK. If your OAuth client form-encodes credentials inside the Basic header, set
`oauth_basic_auth_form_encoded=True` on `DatabricksMockConfig` to use that
encoding for the mock. Clients can also send credentials in the token request's
form body in either mode.

```python
from semblance_databricks import (
    DatabricksMock,
    DatabricksMockConfig,
    OAuthClientCredentials,
)

dbx = DatabricksMock(
    DatabricksMockConfig(
        auth="strict",
        oauth_clients=(OAuthClientCredentials("local-sp", "local-secret"),),
    )
)
dbx.load_bundled_fixture()
app = dbx.as_fastapi()
```

The pinned SDK discovers `/oidc/v1/authorize` and `/oidc/v1/token` from
`/oidc/.well-known/oauth-authorization-server`. The
`/oidc/.well-known/openid-configuration` route is an endpoint discovery alias
and does not provide full OpenID Connect discovery metadata. The mock
auto-approves valid local authorization requests and redirects the code and
caller-supplied `state` to the registered callback. Access tokens last one hour
and refresh tokens seven days by default, matching Databricks custom app
integration defaults. Set
`oauth_refresh_token_rotation=True` to model single-use rotation, with an
optional `oauth_absolute_session_ttl` cap. These lifetime values are seconds.
See Databricks' [OAuth U2M guide](https://docs.databricks.com/aws/en/dev-tools/auth/oauth-u2m)
and [custom OAuth app policy](https://docs.databricks.com/api/o-auth/v1/create-custom-o-auth-app-integration)
for the upstream protocol and policy fields represented here.

```python
OAuthClientCredentials(
    client_id="local-user-app",
    redirect_uris=("http://localhost:8020/callback",),
)
```

A client with a secret and no redirect URIs is enabled for client credentials
by default. A browser client with redirect URIs is not; set
`allow_client_credentials=True` explicitly if a confidential app should support
both browser login and service-principal tokens.

### Security profiles

Set `DatabricksMockConfig(security=profile)` to exercise operation scopes,
fixture identities, and resource access rules. Use `security_tenant` for
workspace tenancy and `enforce_workspace_acls` for representative workspace
permissions. Configure `oauth_login` for browser sign-in and `oauth_device` to
exercise device sign-in. [API security profiles guide](https://semblance.readthedocs.io/en/latest/guides/security/#configure-the-adapter-profiles)

## Fixtures

YAML/JSON version 1. Extra fields are rejected. Fixtures are **data only**. Secret **values** are never returned on REST (list and put only; there is no get-key).

`load_bundled_fixture()` loads the shipped `acme` workspace. Use `load_fixture(path)` for your own files. Advance cluster/run state with `dbx.tick()`.

## Pagination

List endpoints use `page_size` or `limit` plus `page_token` / `next_page_token`. Tokens are opaque and checksummed. Tampering returns 400 `INVALID_PARAMETER_VALUE`.

## Known unsupported

- Unity Catalog, Model Serving, DLT / Spark Declarative Pipelines
- Jobs API 2.0 as primary (optional 2.1 aliases are representative)
- Real Spark/SQL execution (statements use fixture or allow-listed callbacks)

Unknown paths return Databricks-style 404. Known stubs such as `clusters/permanent-delete` and `dbfs/add-block` return 501 only when `auth=strict`.

## Security

- Do not put production secrets in fixtures or tokens used with this mock
- Tokens are compared in-process and never written to error bodies
- Query/SQL/run-output behavior must be allow-listed Python, never YAML eval

## License

MIT. Databricks is a trademark of its respective owners.
