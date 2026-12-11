# Adapter Python reference

Import the Databricks API from `semblance_databricks` and the Foundry API
from `semblance_foundry`. Both packages export their builder, configuration,
token grants, OAuth client registrations, and test helpers.

| API | Result |
|---|---|
| `FoundryMock(config=None)` / `DatabricksMock(config=None)` | Build a mock with empty fixture state. Use the corresponding configuration class. |
| `mock.load_fixture(path)` | Load a YAML or JSON fixture and return the builder. Invalid files can raise I/O, parsing, or validation errors. |
| `mock.load_bundled_fixture(name="acme")` | Load the bundled data and return the builder. Unknown names raise `ValueError`. |
| `mock.as_fastapi()` | Return the FastAPI app with the adapter's routes. |
| `mock.reset_security()` | Clear local OAuth grants and reset the fixture security runtime. Returns `None`. |
| `foundry.register_query(api_name, fn)` | Register a query callback. See [query callbacks](../guides/foundry.md#query-callbacks). |
| `databricks.register_statement(key, fn)` | Register an allow-listed SQL statement callback keyed by the fixture. |
| `databricks.tick()` | Advance simulated cluster and job-run state by one tick. Returns `None`. |

## Configuration and credentials

`FoundryMockConfig` and `DatabricksMockConfig` accept a generation seed,
legacy `auth` mode, `tokens`, `oauth_clients`, and an optional
`security` profile. Use the corresponding adapter guide for
[Foundry defaults](../guides/foundry.md#auth-modes) and
[Databricks defaults](../guides/databricks.md#auth-modes).

- `TokenGrant(token, scopes=(), subject=None)` registers a fixture bearer
  token. A security profile can associate the token with its subject.
- Foundry's `OAuthClientCredentials` describes a confidential client.
  `OAuthPublicClient` describes a public browser client with callback URLs.
- Databricks uses `OAuthClientCredentials` for confidential and public
  clients. Omit the secret for a public client. See its
  [browser registration](../guides/databricks.md#browser-oauth-and-refresh).
- `FoundryProject` associates an ontology set with the view and query
  roles used by Foundry security profiles.

### Shared runtime options

| Options | Behavior |
| --- | --- |
| `seed` | Controls repeatable random choices and fixture ID generation. |
| `auth`, `tokens` | Select a legacy authentication mode and register accepted bearer credentials. With a `security` profile, keep `auth="optional"`. |
| `error_rate`, `error_codes` | Probability from 0 to 1 and the list of statuses to simulate. `error_codes=None` uses `[500]`. |
| `latency_ms`, `jitter_ms`, `rate_limit` | Simulated delay, variation in milliseconds, and per-route requests per second. |
| `default_page_size`, `max_page_size` | Default and maximum page size for adapter list operations. |
| `oauth_clients`, `oauth_access_token_ttl` | Local client registrations and positive access token lifetime in seconds. |
| `oauth_login`, `oauth_oidc`, `oauth_clock` | Fixture user sign-in, signed tokens, and a clock to drive OAuth time. Login and OIDC require a configured client. |
| `security`, `security_tenant` | Policy profile and optional tenant assigned to fixture resources. The tenant option requires a profile. |

### Foundry options

| Options | Behavior |
| --- | --- |
| `stateful` | Compatibility field accepted by the configuration. The adapter keeps loaded ontology data in memory. |
| `oauth_auto_approve`, `oauth_consent_mode` | Select automatic approval, simulated denial, or interactive browser consent. |
| `security_projects` | Project role rules grouped by ontology. Requires a security profile and unique projects and ontology assignments. |

### Databricks options

| Options | Behavior |
| --- | --- |
| `clock` | `"virtual"` uses explicit `tick()` calls, while `"real"` advances lifecycle state with requests. |
| `org_id` | Value of the workspace organization ID response header. `None` omits the header. |
| `fail_stage` | Inject an HTTP 500 at `"before_validate"`, `"before_write"`, or `"after_write"` on supported create routes. |
| `dbfs_temp_dir`, `dbfs_max_files`, `dbfs_max_bytes` | Optional backing directory and limits for DBFS writes. |
| `max_json_body_bytes` | Positive limit on the size of incoming JSON bodies. |
| `enforce_workspace_acls`, `jobs_in_folders_preview` | Enable simulated workspace ACL checks with a security profile and opt into the job folder permission behavior. |
| `oauth_refresh_token_ttl`, `oauth_refresh_token_rotation`, `oauth_absolute_session_ttl` | Refresh lifetime in seconds, rotation, and optional absolute lifetime. Setting an absolute limit requires rotation and a limit at least as long as the refresh lifetime. |
| `oauth_basic_auth_form_encoded` | Decode Basic OAuth client credentials using form encoding. |
| `oauth_device`, `oauth_simulator_revocation` | Enable local device authorization and the simulator revocation endpoint. Both require a configured OAuth client. |

Configuration validation raises `ValueError` for invalid options, duplicate
client IDs, or unsupported option combinations. See the adapter guides for
[Foundry authentication](../guides/foundry.md#auth-modes) and
[Databricks authentication](../guides/databricks.md#auth-modes).

## Test clients

Install `semblance-foundry[test]` or `semblance-databricks[test]`.

`foundry_test_client(mock=None, *, fixture=None, config=None)` and
`databricks_test_client(mock=None, *, fixture=None, config=None)` return
a FastAPI `TestClient`. Pass a preloaded mock or let the helper create
one and load your fixture. Both default to the bundled fixture when no mock
or fixture is supplied. The helper uses the passed mock as-is.

`FoundryMockContext` and `DatabricksMockContext` accept keyword-only
`seed=42`, `fixture=None` and `config=None`. The context loads the
fixture, returns a client on entry, and clears fixture state and closes the
client on exit.

```python
from semblance_databricks import DatabricksMockContext

with DatabricksMockContext() as client:
    response = client.get("/api/2.1/clusters/list")
    assert response.status_code == 200
```

## Foundry signatures

The [SDK walkthrough](../guides/foundry.md#point-a-python-sdk-client-at-the-mock)
runs the builder with a fixture ontology. See the
[Foundry fixture schema](foundry-fixtures.md) for accepted fields and load errors.
A successful fixture load replaces the builder's ontology data and preserves
registered query callbacks. Build the app after loading its fixture.

::: semblance_foundry.app.FoundryMock

::: semblance_foundry.state.OntologyMutations

::: semblance_foundry.config.FoundryMockConfig

::: semblance_foundry.config.FoundryProject

::: semblance_foundry.config.TokenGrant

::: semblance_foundry.config.OAuthClientCredentials

::: semblance_foundry.config.OAuthPublicClient

::: semblance_foundry.testing.FoundryMockContext

::: semblance_foundry.testing.foundry_test_client

::: semblance_foundry.testing.acme_client_iter

::: semblance_foundry.fixtures.loaders.bundled_acme_path

::: semblance_foundry.fixtures.loaders.load_fixture_file

::: semblance_foundry.fixtures.loaders.parse_fixture

::: semblance_foundry.fixtures.loaders.apply_fixture

## Databricks signatures

The [SDK walkthrough](../guides/databricks.md#point-a-python-sdk-client-at-the-mock)
exercises the bundled workspace. See the
[Databricks fixture schema](databricks-fixtures.md) for accepted fields and load errors.
`DatabricksMock.load_bundled_fixture()` updates the builder and returns it.
The package-level `load_bundled_fixture()` returns a parsed fixture document.

::: semblance_databricks.app.DatabricksMock

::: semblance_databricks.config.DatabricksMockConfig

::: semblance_databricks.config.TokenGrant

::: semblance_databricks.config.OAuthClientCredentials

::: semblance_databricks.testing.DatabricksMockContext

::: semblance_databricks.testing.databricks_test_client

::: semblance_databricks.testing.acme_client_iter

::: semblance_databricks.fixtures.loaders.load_bundled_fixture

::: semblance_databricks.fixtures.loaders.bundled_acme_path

::: semblance_databricks.fixtures.loaders.load_fixture_file
