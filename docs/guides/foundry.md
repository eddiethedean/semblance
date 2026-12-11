# Foundry Adapter

Unofficial local HTTP simulation of selected [Palantir Foundry API v2](https://www.palantir.com/docs/foundry/api/v2) ontology-read operations, shipped as the independently versioned `semblance-foundry` package.

This adapter is **not affiliated with, endorsed by, or equivalent to Palantir**. It simulates ontology reads and representative access policies with local fixtures for client development and CI.

Install it separately from core Semblance:

```bash
pip install "semblance-foundry[test]"
```

For CLI-only use, install `semblance-foundry` without the `[test]` extra.

This guide follows `main`. To use the latest source, install core and the
adapter together from the repository root.

```bash
python -m pip install -e . -e "packages/semblance-foundry[test]"
```

Foundry adapter 0.4.0 requires Python 3.11+ and `semblance>=0.12.0,<1.0`. On Python 3.10, use `semblance-foundry<0.2` with `semblance<0.10`. The ontology operations were checked against public API v2 documentation dated **2026-08-18**.

## Quick start

```python
from semblance_foundry import FoundryMock, FoundryMockConfig
from semblance_foundry.testing import foundry_test_client

foundry = FoundryMock(FoundryMockConfig(seed=42, auth="optional"))
foundry.load_bundled_fixture()
client = foundry_test_client(foundry)

r = client.get("/api/v2/ontologies/acme/objects/Employee?pageSize=2")
assert r.status_code == 200
```

`load_bundled_fixture()` loads the shipped `acme` ontology. Use `load_fixture(path)` for your own YAML or JSON.

CLI:

```bash
semblance-foundry fixture init --output foundry.yaml
semblance-foundry validate foundry.yaml
semblance-foundry operations
semblance-foundry serve --fixture foundry.yaml --port 8765
```

Omitting `--fixture` serves the bundled `acme` example.

## Auth modes

- `disabled` — ignore `Authorization`
- `optional` (default) — missing token is OK; malformed `Bearer` values return 401
- `strict` — requires a configured static token or a valid access token issued by this mock.

Authentication errors never echo credentials. Set `FoundryMockConfig.oauth_clients`
to a tuple of `OAuthClientCredentials` to enable the local client credentials
grant at `POST /multipass/api/oauth2/token`. Send a URL encoded form with
`grant_type=client_credentials` and authenticate the client using the form or
HTTP Basic. Strict auth accepts the issued bearer token until it expires.

Register `OAuthPublicClient` with an HTTP(S) callback to use
`GET /multipass/api/oauth2/authorize` with S256 PKCE. Consent is automatically
approved by default. Set `oauth_consent_mode="interactive"` to show an
Allow/Deny page for the registered application and requested scopes. Its
submission is tied to the initiating browser and expires after five minutes.
`oauth_auto_approve=False` keeps the simulated denial behavior and redirects to
the registered callback with `access_denied`. Request `offline_access` to
exercise refresh token rotation. The mock accepts retries for 60 seconds,
rejects later reuse, and invalidates the grant. SDK sign-out calls
`POST /multipass/api/oauth2/revoke_token`.

The shared engine uses one-hour access tokens, ten-minute authorization codes,
30-day refresh-token idle lifetime, `offline_access` for refresh, a 60-second
retry grace period for rotated tokens, rotation enabled, and no absolute
session cap. Confidential clients accept HTTP Basic and form credentials;
public clients use `none`. Basic credentials use form-url-encoding rules. The
adapter does not expose OAuth discovery metadata. Automatic approval is the
default. Interactive consent is opt-in and each pending browser transaction
expires after five minutes. Keep `oauth_auto_approve=True` (the default) to
present the consent page when `oauth_consent_mode="interactive"` is set.

See the [core OAuth configuration reference](oauth.md#configuration-reference)
for the shared policy, client, discovery, consent, and response-format options.

See the [same-origin OSDK browser example](https://github.com/eddiethedean/semblance/tree/main/examples/foundry_browser_oauth)
for a runnable app that signs in, reads fixture data, refreshes, and signs out.

### Security profiles

Set `FoundryMockConfig(security=profile)` to exercise operation scopes, row and
property visibility, and permissions on relationships and queries. Leave
`auth` at its default when supplying a profile. Use `security_projects` with
`FoundryProject` entries to simulate separate ontology view and query roles,
and use `oauth_login` to enable Multipass sign-in as a fixture user.
[API security profiles](security.md)

### Browser origins

Use the same origin for the frontend and the mock, or proxy both `/api` and
`/multipass/api` through the frontend's dev server and point the OSDK client
at that server. If the frontend and mock use different ports, they have
different origins. For direct cross-origin requests, wrap the FastAPI app
returned by `mock.as_fastapi()`:

```python
from starlette.middleware.cors import CORSMiddleware

app = CORSMiddleware(
    mock.as_fastapi(),
    allow_origins=["http://localhost:8080"],
    allow_methods=["GET", "POST"],
    allow_headers=["*"],
)
```

Set `allow_origins` to the frontend's exact origin. Register the frontend's
callback URL separately. CORS must wrap the mock so it can answer preflight
requests before strict bearer authentication runs.

## Ontology API coverage

| Level | Operations |
|---|---|
| exact | list/get ontologies, object types, objects, linked objects, action types (metadata), query types |
| representative | object search (`eq` / `and` of `eq` only), query execute (static fixture or allow-listed Python callback) |
| unsupported | apply, applyBatch |

Unknown paths return a Foundry-style 404. Apply / applyBatch return `501 UnsupportedOperation` only when `auth=strict`; otherwise 404.

Unsupported operations also include aggregates, object sets, datasets, transactions, orchestration, and streams.

Browse the [Foundry operation table](foundry-coverage.md) before installing. The live compatibility table is also served at `/.well-known/foundry-mock-compatibility.json`.

## Fixtures

YAML/JSON version 1. Extra fields are rejected. Fixtures are data only.

### Query callbacks

Register query callbacks in Python.

```python
foundry.register_query("employeesByOffice", lambda params, state: {"data": []})
```

When using a security profile, the callback receives the objects, properties,
and relationships the query request can read. A response projection on
`POST /api/v2/ontologies/{ontology}/queries/{queryApiName}/execute` then shapes
the returned result before serialization. For a callback returning
`{"count": 2, "data": ["hq", "lab"]}`, use a projection model with both
`count` and `data` to retain those fields.
[Foundry query authorization](security.md#foundry-query-authorization)

## Pagination

List endpoints use `pageSize` / `pageToken` / `nextPageToken`. Tokens are opaque and checksummed. Tampering or cross-resource reuse returns `InvalidPageToken` (400).

## Point a Python SDK client at the mock

Install the adapter and pinned SDK:

```bash
python -m pip install "semblance-foundry[sdk]"
```

Save this as `foundry_local.py` to serve the bundled ontology with a
fixture-only service principal:

```python
from semblance_foundry import FoundryMock, FoundryMockConfig, OAuthClientCredentials

mock = FoundryMock(
    FoundryMockConfig(
        auth="strict",
        oauth_clients=(
            OAuthClientCredentials(
                "local-service", "local-test-secret", ("api:use-ontologies-read",)
            ),
        ),
    )
)
app = mock.load_bundled_fixture().as_fastapi()
```

```bash
python -m uvicorn foundry_local:app --host 127.0.0.1 --port 8765
```

Save this as `check_foundry.py` and run `python check_foundry.py` in a second terminal:

```python
from foundry_sdk import Config, ConfidentialClientAuth, FoundryClient

auth = ConfidentialClientAuth(
    client_id="local-service",
    client_secret="local-test-secret",
    scopes=["api:use-ontologies-read"],
    should_refresh=False,
)
client = FoundryClient(
    auth=auth, hostname="127.0.0.1:8765", config=Config(scheme="http", timeout=5)
)
ontologies = [item.api_name for item in client.ontologies.Ontology.list().data]
assert ontologies == ["acme"]
print(ontologies)
```

The SDK sends its token and ontology requests to loopback. The assertion
exercises the SDK's decoding of the fixture response. Use Foundry for testing
live data, actual permissions, and unmodeled operations.

## Testing with the official SDK

CI runs `foundry-platform-sdk==1.101.0` against a local server to check token
issuance, authenticated ontology requests, browser sign-in, refresh, and
sign-out. To run the Python SDK tests from the repository root, install the
core and adapter from the same checkout.

```bash
python -m pip install -e ".[dev]" -e "packages/semblance-foundry[dev,sdk]"
python -m pytest packages/semblance-foundry/tests/compat/test_sdk.py -m sdk
```

The TypeScript compatibility test runs the published `@osdk/oauth@1.16.0`
browser build in Chromium and sends HTTP requests to the local mock. Use
Node.js 22, as in CI.

```bash
osdk_tests=packages/semblance-foundry/tests/compat/typescript
npm ci --prefix "$osdk_tests"
npm exec --prefix "$osdk_tests" -- playwright install chromium
python -m pytest packages/semblance-foundry/tests/compat/test_typescript_sdk.py -m sdk
```

Set `SEMBLANCE_CHROMIUM_CHANNEL=chrome` to use an installed Google Chrome
instead of downloading Playwright's Chromium.

## Further reading

- [Author and validate a fixture](fixtures.md)

- [Foundry package README](https://github.com/eddiethedean/semblance/blob/main/packages/semblance-foundry/README.md)
- [Foundry package plan](../semblance_foundry_plan.md) (milestones beyond ontology-read)
