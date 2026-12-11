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
