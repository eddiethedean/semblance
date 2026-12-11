# Databricks Adapter

Unofficial local HTTP simulation of selected [Databricks workspace REST](https://docs.databricks.com/api/workspace/) operations, shipped as the independently versioned `semblance-databricks` package.

This adapter is **not affiliated with, endorsed by, or equivalent to Databricks**. It does not run Spark, jobs, or SQL engines. It is a test double for client development and CI.

Install it separately from core Semblance:

```bash
pip install "semblance-databricks[test]"
```

For CLI-only use, install `semblance-databricks` without the `[test]` extra.

This guide follows `main`. To use the latest source, install core and the
adapter together from the repository root.

```bash
python -m pip install -e . -e "packages/semblance-databricks[test]"
```

Databricks adapter 0.5.0 requires Python 3.11+ and `semblance>=0.12.0,<1.0`. On Python 3.10, use `semblance-databricks<0.2` with `semblance<0.10`. The workspace operations were checked against public REST documentation dated **2026-08-19**.

## Quick start

```python
from semblance_databricks import DatabricksMock, DatabricksMockConfig
from semblance_databricks.testing import databricks_test_client

dbx = DatabricksMock(DatabricksMockConfig(seed=42, auth="optional"))
dbx.load_bundled_fixture()
client = databricks_test_client(dbx)

r = client.get("/api/2.1/clusters/list?page_size=2")
assert r.status_code == 200
```

`load_bundled_fixture()` loads the shipped `acme` workspace. Use `load_fixture(path)` for your own YAML or JSON. Advance cluster and run state with `dbx.tick()`.

CLI (default port **8766**):

```bash
semblance-databricks fixture init --output databricks.yaml
semblance-databricks validate databricks.yaml
semblance-databricks operations
semblance-databricks serve --fixture databricks.yaml --port 8766
```

Omitting `--fixture` serves the bundled `acme` example.

## JSON request bodies

Routes that parse JSON require `Content-Type: application/json`. When using
the test client, pass the payload as `json=...` to set the header automatically.
Requests with a missing or unsupported content type on these routes return HTTP
415. Bodyless operations such as deleting a warehouse can omit the header.

The mock streams JSON bodies and returns HTTP 413 when a request exceeds the
8 MiB default limit. Set a positive number of bytes with
`DatabricksMockConfig(max_json_body_bytes=...)` to change the limit. DBFS
uploads also count toward the separate total storage limit set by
`dbfs_max_bytes`.

## Auth modes

- `disabled` — ignore `Authorization`
- `optional` (default) — missing token is OK; malformed `Bearer` values return 401
- `strict` — token must be in `DatabricksMockConfig.tokens`, or be an active
  workspace OAuth access token with the `all-apis` scope. This includes tokens
  from service-principal and browser authorization flows.

Authentication errors never echo credentials. Set `DatabricksMockConfig.oauth_clients`
to enable workspace-level client credentials at the Databricks-compatible
`/oidc/v1/token` endpoint. The pinned SDK discovers this endpoint through
`/oidc/.well-known/oauth-authorization-server`. Both that route and the OpenID
configuration alias use Semblance's shared discovery generator; Databricks
supplies its `/oidc` issuer path and workspace scopes. The mock supports the
`all-apis` scope with an access token lifetime of one hour by default. The SDK
uses client credentials to obtain a new token after expiry.

Databricks uses the shared engine with one-hour access tokens, ten-minute
authorization codes, seven-day refresh-token idle lifetime, and
`offline_access` as the refresh scope. Refresh-token rotation is disabled by
default, so a refresh token remains reusable until its original deadline;
`oauth_refresh_token_rotation=True` enables rotation. The default absolute
session cap is unset, and client-credentials requests cannot use
`offline_access`. Browser requests are automatically approved, Basic client
credentials use raw Latin-1 decoding by default, and no revocation route is
mounted. The workspace scopes are `all-apis` and `offline_access`.

See the [core OAuth configuration reference](oauth.md#configuration-reference)
for the shared policy, client, discovery, consent, and response-format options.

### Browser OAuth and refresh

Register a browser app with its exact callback URI. Public clients omit the
secret; confidential browser clients may include one. Authorization uses the
authorization-code grant with S256 PKCE. By default the simulator auto-approves
valid requests and returns the code to the registered callback. Set
`oauth_login` to require sign-in as a fixture user.

```python
from semblance_databricks import DatabricksMockConfig, OAuthClientCredentials

config = DatabricksMockConfig(
    auth="strict",
    oauth_clients=(
        OAuthClientCredentials(
            client_id="local-browser-app",
            redirect_uris=("http://localhost:8020/callback",),
        ),
    ),
    oauth_refresh_token_rotation=True,
    oauth_absolute_session_ttl=2_592_000,
)
```

Request `all-apis offline_access` for workspace API access plus a refresh
token. `offline_access` alone can issue refresh-capable credentials, but does
not authorize workspace routes; `all-apis` is required by strict workspace
authentication. The callback in the authorization request must exactly match
the registered URI, and the client must use S256 PKCE.

Access tokens last one hour and refresh tokens last seven days by default. With
the default `oauth_refresh_token_rotation=False`, a refresh token is reusable
until its original seven-day deadline; using it does not move that deadline.
Set `oauth_refresh_token_rotation=True` to issue a replacement refresh token
on refresh. The previous token is invalid immediately. Replaying it revokes the
active grant, including its access tokens. Each replacement gets a new idle
lifetime. An optional `oauth_absolute_session_ttl` starts when the authorization
code is exchanged and prevents further refreshes after that duration, even as
rotation renews the idle lifetime. Access tokens already issued keep their own
expiry. The cap is specified in seconds, must be at least the configured
refresh-token lifetime, and is available only with rotation enabled.

See Databricks' [OAuth U2M guide](https://docs.databricks.com/aws/en/dev-tools/auth/oauth-u2m)
and [custom OAuth app integration policy](https://docs.databricks.com/api/o-auth/v1/create-custom-o-auth-app-integration)
for the upstream client flow and token-policy fields represented here.

### Security profiles

Set `DatabricksMockConfig(security=profile)` to exercise operation and resource
policies with fixture users and service principals. Leave `auth` at its default
when supplying a profile. Set `security_tenant` to bind the mock workspace to a
tenant, and enable `enforce_workspace_acls` to exercise representative cluster,
job, run, and SQL warehouse permissions. Configure `oauth_device` alongside
`oauth_login` to simulate device sign-in.
[API security profiles](security.md)

Cluster creation policies evaluate the validated create settings. The resource
kind is `clusters`, the owner is the authenticated creator, and the tenant
comes from `security_tenant`. The operation policy's `owner_field` and
`tenant_field` use those same values. Without a configured workspace tenant,
cluster creation provides no tenant and a tenant-scoped policy denies the
request. Field-level write rules still check every submitted field name.
Later cluster policy checks use the stored creator and the configured workspace
tenant. Clusters loaded from fixtures have no recorded creator.

Enable `jobs_in_folders_preview=True` alongside `enforce_workspace_acls=True`
to test the Jobs & Pipelines in folders preview. Mark eligible jobs in the
fixture with `in_workspace_folder: true`. The mock evaluates the job's fixture
eligibility and ACL entries. Configure the desired job grants directly because
the mock skips folder ACL inheritance. A user with only `CAN_EDIT` can reset
settings on an eligible job while keeping its run-as setting. When the current
settings explicitly set `run_as`, the replacement must carry the same value.
Changing or clearing it requires `CAN_MANAGE`, `IS_OWNER`, or workspace admin
access. [Databricks job ACLs](https://docs.databricks.com/aws/en/security/auth/access-control/#job-acls)

### Permissions PATCH

For cluster, job, and SQL warehouse fixtures, send an `access_control_list`
with one entry per principal. Each entry names a `user_name`, `group_name`, or
`service_principal_name` and a single direct `permission_level`. The fixture
also accepts `all_permissions` containing one direct grant. PATCH replaces the
named principal's direct grant and retains its inherited grants from
`all_permissions` entries marked `inherited: true`. Omitted principals keep
their grants. GET returns the updated grants in `all_permissions`.

Each resource type accepts the levels modeled by its workspace ACL. A job
accepts `CAN_EDIT` when its folder fixture and preview setting enable it.
Duplicate principals, malformed entries, and invalid levels return HTTP 400.

With workspace ACL enforcement enabled, only a workspace admin can change
job ownership. An ownership change must leave exactly one direct `IS_OWNER`
grant. To transfer ownership, include the previous owner's replacement
permission and the new owner's `IS_OWNER` grant in the same PATCH. Existing
fixtures without an explicit owner still accept ordinary permission updates.

Authorization and validation finish before the ACL or state revision changes.
An empty update or a repeated update with the same grants leaves the revision
intact. [Databricks permissions PATCH](https://docs.databricks.com/api/access-management/v1/update-object-permissions)

## Workspace REST API coverage

Phases A–D from the [Databricks package plan](../semblance_databricks_plan.md): cluster/job/run reads, writes and virtual-clock lifecycle, warehouses, secrets **metadata only**, DBFS stubs, libraries/events, permissions, SQL statement chunks (no Spark).

Unknown paths return a Databricks-style 404. Known stubs (`permanent-delete`, `dbfs/add-block`) return `501 FEATURE_DISABLED` only when `auth=strict`; otherwise 404.

Jobs primary paths are **2.2**. Optional `/api/2.1/jobs/...` aliases are representative. Secret **values** are never returned on REST.

Browse the [Databricks operation table](databricks-coverage.md) before installing. The live compatibility table is served at `/.well-known/semblance-databricks-compat.json`.

## Point a Python SDK client at the mock

Install the adapter and pinned SDK. Start the server with the bundled
`acme` workspace and a fixture-only token:

```bash
python -m pip install "semblance-databricks[sdk]"
semblance-databricks serve --host 127.0.0.1 --port 8766 --auth strict --token local-static-token
```

Save this as `check_databricks.py` and run `python check_databricks.py`
in another terminal in the same environment:

```python
from pathlib import Path
from tempfile import TemporaryDirectory

from databricks.sdk import WorkspaceClient

with TemporaryDirectory() as directory:
    workspace = WorkspaceClient(
        host="http://127.0.0.1:8766",
        token="local-static-token",
        auth_type="pat",
        config_file=str(Path(directory) / "databrickscfg"),
    )
    names = {cluster.cluster_name for cluster in workspace.clusters.list()}

assert names == {"ingest-1", "ingest-2", "ingest-3", "ingest-4"}
print(sorted(names))
```

The SDK's `host` is the loopback URL. The CLI's `--host` is the server's
bind address. The token is local fixture data. The SDK call exercises cluster
listing, while cluster compute and cloud execution require Databricks.

## Testing with the official SDK

CI uses `databricks-sdk==0.57.0` to test cluster listing, service-principal
token discovery and reacquisition, and browser sign-in and refresh against
a local server. To run these tests from the repository root, install the core
and adapter from the same checkout.

```bash
python -m pip install -e ".[dev]" -e "packages/semblance-databricks[dev,sdk]"
python -m pytest packages/semblance-databricks/tests/compat -m sdk
```

The device-login test also requires the pinned Linux Databricks CLI 1.29.0
binary, `SEMBLANCE_DATABRICKS_CLI` pointing to that binary, and Docker with the
pinned `linux/amd64` image. Without the binary setting the device test skips.
See the [CI setup](https://github.com/eddiethedean/semblance/blob/main/.github/workflows/sdk-compatibility.yml)
for the binary checksum and image reference.

## Further reading

- [Author and validate a fixture](fixtures.md)

- [Databricks package README](https://github.com/eddiethedean/semblance/blob/main/packages/semblance-databricks/README.md)
- [Databricks package plan](../semblance_databricks_plan.md)
