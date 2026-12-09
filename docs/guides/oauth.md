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
