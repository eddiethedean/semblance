# semblance-foundry

**Unofficial** local HTTP simulation of selected [Palantir Foundry API v2](https://www.palantir.com/docs/foundry/api/v2) ontology-read operations.

This package is **not affiliated with, endorsed by, or equivalent to Palantir**. It simulates ontology reads and representative access policies with local fixtures for client development and CI.

Verified against public API v2 documentation dated **2026-08-18**. See `compatibility.yaml` (also served at `/.well-known/foundry-mock-compatibility.json`).

Version 0.4.0 requires Python 3.11+ and `semblance>=0.12.0,<1.0`. On Python 3.10, use `semblance-foundry<0.2` with `semblance<0.10`.

## Install

```bash
pip install "semblance-foundry[test]"
```

The `[test]` extra installs the in-process HTTP client used in the quick start.
For CLI-only use, `pip install semblance-foundry` is enough.

To use the latest source on `main`, install core and the adapter from a clone of this repository:

```bash
pip install -e ".[dev]"
pip install -e "packages/semblance-foundry[dev]"
```

To run the Python SDK compatibility tests from the repository root, add the
`[sdk]` extra to the editable adapter install.

```bash
python -m pip install -e "packages/semblance-foundry[dev,sdk]"
python -m pytest packages/semblance-foundry/tests/compat/test_sdk.py -m sdk
```

CI tests `foundry-platform-sdk==1.101.0` and the TypeScript OAuth client `@osdk/oauth@1.16.0`. See the [Foundry guide](https://semblance.readthedocs.io/en/latest/guides/foundry/#testing-with-the-official-sdk) for the Chromium test setup.

## Quick start (HTTP)

```python
from semblance_foundry import FoundryMock, FoundryMockConfig
from semblance_foundry.testing import foundry_test_client

foundry = FoundryMock(FoundryMockConfig(seed=42, auth="optional"))
foundry.load_bundled_fixture()
client = foundry_test_client(foundry)

r = client.get("/api/v2/ontologies/acme/objects/Employee?pageSize=2")
assert r.status_code == 200
```

CLI:

```bash
semblance-foundry fixture init --output foundry.yaml
semblance-foundry validate foundry.yaml
semblance-foundry operations
semblance-foundry serve --fixture foundry.yaml --port 8765
# or: semblance-foundry serve   # bundled acme fixture
```

See the [Python SDK quick start](https://semblance.readthedocs.io/en/latest/guides/foundry/#point-a-python-sdk-client-at-the-mock) for the client URL and fixture credentials.

## Auth modes

- `disabled` — ignore `Authorization`
- `optional` (default) — missing token is OK; malformed `Bearer` values return 401
- `strict` — requires a configured static token or a valid access token issued by this mock.

Authentication errors never echo credentials.

### OAuth client credentials

Register local clients to enable `POST /multipass/api/oauth2/token`:

```python
from semblance_foundry import FoundryMock, FoundryMockConfig, OAuthClientCredentials

mock = FoundryMock(
    FoundryMockConfig(
        auth="strict",
        oauth_clients=(OAuthClientCredentials("local-app", "local-secret"),),
    )
).load_bundled_fixture()
app = mock.as_fastapi()
```

Serve the app with Uvicorn, then send `grant_type=client_credentials` as
`application/x-www-form-urlencoded`. Supply `client_id` and `client_secret` in
the form or use HTTP Basic. Use the returned `access_token` as a bearer token
on ontology requests. Tokens expire after `oauth_access_token_ttl` seconds
(3600 by default). Repeat the grant to get a new token.

Clients can configure a `scopes` allow-list for issuance. Use a security profile
to apply scope and ontology access rules to API requests.

### OAuth authorization code with PKCE

Register a public app with its callback URI and run the mock in strict auth mode:

```python
from semblance_foundry import FoundryMock, FoundryMockConfig, OAuthPublicClient

app = (
    FoundryMock(
        FoundryMockConfig(
            auth="strict",
            oauth_clients=(
                OAuthPublicClient(
                    "local-browser",
                    ("http://localhost:8080/auth/callback",),
                    scopes=("api:use-ontologies-read",),
                ),
            ),
        )
    )
    .load_bundled_fixture()
    .as_fastapi()
)
```

Point the OAuth client at the mock's base URL and use its registered HTTP(S)
callback. By default, the authorize route simulates consent by redirecting back
with a code and the request's `state`. Set `oauth_consent_mode="interactive"`
to show a local Allow/Deny page with the registered application and requested
scopes. Consent submissions are bound to the initiating browser and expire
after five minutes. Use `oauth_auto_approve=False` to preserve the
simulated-denial behavior in either mode. Codes require S256 PKCE, expire after
10 minutes, and can be exchanged once.
Confidential clients can also use PKCE by configuring `redirect_uris` on
`OAuthClientCredentials`. They authenticate on token and revocation requests
with form credentials or HTTP Basic.

For browser clients, serve the frontend and mock from the same origin or proxy
`/api` and `/multipass/api` through the frontend's dev server and use that server
as the Foundry base URL. If the frontend calls the mock directly from a different
origin, configure CORS for the frontend origin. Registering its callback URL
alone does not allow the browser to exchange the code across origins.

Request `offline_access` during authorization to receive a refresh token. Each
successful refresh rotates the refresh token. An optional `scope` field narrows
the new access token to a subset of the original scopes. The refresh token
keeps the original grant. A retry within 60 seconds keeps the current refresh
token and honors the requested access scope. Reuse after the grace period
invalidates the grant and its access tokens. Refresh tokens expire after 30 days
without use.

`POST /multipass/api/oauth2/revoke_token` accepts a form encoded `token` and
the client ID (plus the secret or HTTP Basic for confidential clients). Revoking
a user access or refresh token invalidates the associated grant. An expired
access token can still revoke its grant while the refresh token remains valid.
For a client credentials token, revocation invalidates that token. Repeated
revocations return HTTP 200.

See the [runnable same-origin browser example](https://github.com/eddiethedean/semblance/tree/main/examples/foundry_browser_oauth)
for a pinned `@osdk/oauth` client that signs in, reads fixture data, refreshes,
and signs out.

### Security profiles

Set `FoundryMockConfig(security=profile)` to apply fixture identity, object,
link, and query policies. Use `oauth_login` for fixture user sign-in and
`security_projects` to configure view and query roles. Query callbacks receive
a filtered ontology view, and a query response projection shapes the result
before serialization. [API security profiles guide](https://semblance.readthedocs.io/en/latest/guides/security/#foundry-query-authorization)

## Fixtures

YAML/JSON version 1. Extra fields are rejected. Fixtures are **data only** — no expressions are evaluated. Register query callbacks in Python:

```python
foundry.register_query("employeesByOffice", lambda params, state: {"data": []})
```

`load_bundled_fixture()` loads the shipped `acme` example (one ontology, Employee + Office, `worksAt` links, `renameEmployee` action metadata, and `employeesByOffice` static query result). Use `load_fixture(path)` for your own files.

## Pagination

List endpoints use `pageSize` / `pageToken` / `nextPageToken`. Tokens are opaque and checksummed. Tampering or cross-resource reuse returns `InvalidPageToken` (400). Default page size 100, max 1000.

## Known unsupported

- Action apply / applyBatch — `501 UnsupportedOperation` only when `auth=strict`; otherwise 404
- Aggregates, object sets, datasets, transactions, orchestration, streams
- Search filters other than `eq` and `and` of `eq` (400 `InvalidQuery`)

Unknown paths return Foundry-style 404.

## Compatibility matrix (MVP)

| Level | Operations |
|---|---|
| exact | list/get ontologies, object types, objects, linked objects, action types (metadata), query types |
| representative | object search (`eq`/`and`), query execute (static or callback) |
| unsupported | apply, applyBatch |

## Security

- Do not put production secrets in fixtures or tokens used with this mock
- Tokens are compared in-process and never written to error bodies
- Query/action behavior must be allow-listed Python, never YAML eval

## License

MIT. Palantir and Foundry are trademarks of their respective owners.
