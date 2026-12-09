# OAuth simulation

Use one `OAuthEngine` to issue bearer tokens and protect selected Semblance
routes. The OAuth state is in memory and belongs to that engine instance. Use
local test credentials.

## Serve a protected route

The runnable example registers a confidential client, mounts the OAuth router
and protects `GET /items` with `oauth=issuer`.

```python
{% include-markdown "../../examples/oauth/app.py" %}
```

From the repository root, run `uvicorn examples.oauth.app:app`. Request a
token using a form body or HTTP Basic authentication:

```bash
curl -u local-service:example-secret \
  -d grant_type=client_credentials http://127.0.0.1:8000/oauth/token
```

Use the returned access token:

```bash
curl -H "Authorization: Bearer <access_token>" http://127.0.0.1:8000/items
```

Routes also accept `bearer_tokens` for static test tokens. If a route sets
both options, either credential works. Routes with neither option stay open.
Configured scopes describe issued tokens. Use application logic to simulate
scope-dependent resource permissions.

## Router configuration

The router is opt-in through `app.include_router(create_oauth_router(issuer))`.
Supply `OAuthPaths(authorize=..., token=..., revoke=...)` to use custom paths.

Use `OAuthPolicy.grant_types` to limit the grants an issuer accepts. Disabled
grants are rejected at the engine and token endpoint; the token OpenAPI schema
lists only enabled grants, and the authorize route is omitted when
`authorization_code` is disabled. Each `ClientRegistration` can further limit
its own `grant_types`. The issuer and client lists are intersected. When a
client leaves `grant_types` unset, its existing capabilities are inferred from
its secret, callback URIs, and `allow_client_credentials` setting.

Set `OAuthPolicy.client_authentication_methods` to choose the authentication
methods accepted by the issuer: `client_secret_basic`, `client_secret_post`,
and `none`. A registration can narrow that list with its own
`client_authentication_methods`. By default, confidential clients accept Basic
and form credentials while public clients accept `none`. Public clients cannot
use a secret, and confidential clients cannot use `none`. OpenAPI form fields
are included only when the issuer accepts that form of authentication.

For example, an issuer can serve only a public PKCE client and require that
client to authenticate without a secret:

```python
policy = OAuthPolicy(
    access_token_ttl=3600,
    code_ttl=600,
    refresh_idle_ttl=86400,
    refresh_grace=30,
    refresh_scope="offline_access",
    grant_types=("authorization_code", "refresh_token"),
    client_authentication_methods=("none",),
)
browser = ClientRegistration(
    "browser-app",
    redirect_uris=("http://localhost:8080/callback",),
    scopes=("records:read",),
    grant_types=("authorization_code", "refresh_token"),
    client_authentication_methods=("none",),
)
issuer = OAuthEngine((browser,), policy)
```

For browser clients, register a `ClientRegistration` with a callback URI and
omit the secret. The authorize route supports the authorization code flow
with S256 PKCE and simulates consent. Use `auto_approve=False` on the router
to simulate denial. If the policy sets `refresh_scope="offline_access"`,
requesting that scope during authorization enables refresh tokens. Refresh
tokens rotate by default; set `rotate_refresh_tokens=False` to keep the same
token on refresh. Set `refresh_absolute_ttl` with rotation enabled to cap the
session lifetime even when individual refreshes extend its idle lifetime.
Serve the browser app and mock from the same origin or configure CORS.

Pass `redirect_uri` on the authorize request when the client has more than one
distinct registered callback. A client with one distinct callback can omit it.

Authorization errors return `error`, `error_description`, and any supplied
`state` to the verified callback. Unverified callbacks receive an error
response at the authorize endpoint. The OpenAPI document describes the
authorization query parameters and the token and revocation forms.

Use the [Foundry adapter](foundry.md) when a client expects Palantir's
Multipass paths and defaults.
