# OAuth simulation

Semblance 0.11.0 introduced local OAuth simulation. Use one `OAuthEngine` to
issue bearer tokens and protect selected routes. The engine keeps clients and
OAuth state in memory. Use local test credentials.

## Serve a protected route

The runnable example registers a confidential client, mounts the OAuth router
and protects `GET /items` with `oauth=issuer`.

```python
{% include-markdown "../../examples/oauth/app.py" %}
```

Install the source and start the example from the repository root.

```bash
python -m pip install -e .
python -m uvicorn examples.oauth.app:app --host 127.0.0.1 --port 8000
```

In a second terminal, send an unauthenticated request to see the `401` response.

```bash
curl -i http://127.0.0.1:8000/items
```

Request a token using HTTP Basic client authentication.

```bash
curl -u local-service:example-secret \
  -d grant_type=client_credentials http://127.0.0.1:8000/oauth/token
```

Copy `access_token` from the JSON response and use it to call the protected route.

```bash
curl -H "Authorization: Bearer <access_token>" http://127.0.0.1:8000/items
```

Routes also accept `bearer_tokens` for static test tokens. If a route sets
both options, either credential works. Use the standalone
[`require_oauth(router)` guard](route-signatures.md#scoped-oauth) when a route
needs to enforce OAuth scopes with `Security(..., scopes=[...])`, or use a
[security profile](security.md#protect-a-route) for combined credentials and
resource permissions. Choose one of those approaches per operation. A route
without any authentication rule accepts unauthenticated requests.
Pass `login` to the
OAuth router to simulate signing in as a fixture user.
[API security profiles](security.md)

## Router configuration

The router is opt-in through `app.include_router(create_oauth_router(issuer))`.
Supply `OAuthPaths(authorize=..., token=..., revoke=...)` to use custom paths.

With the default `auto_approve=True`, the router approves authorization
requests automatically when no `consent_page` is provided. Supply a
`consent_page` to show an interactive browser prompt. Its callback receives an
`OAuthConsentRequest` with the validated client ID and scopes, a one-time
transaction ID, and the form `action_url`. The router owns the short-lived,
browser-bound transaction and consumes it once when the form posts `transaction`
and `decision` (`allow` or `deny`). Set `consent_path` when the adapter needs a
provider-specific path. Consent forms use same-origin POSTs; callbacks on another
origin complete through a local continuation page. Set `auto_approve=False` to
deny otherwise valid authorization requests automatically.

Use `OAuthPolicy.grant_types` to limit the grants an issuer accepts. Disabled
grants are rejected at the engine and token endpoint; the token OpenAPI schema
lists only enabled grants, and the authorize route is omitted when
`authorization_code` is disabled. Each `ClientRegistration` can further limit
its own `grant_types`. The issuer and client lists are intersected. When a
client leaves `grant_types` unset, its existing capabilities are inferred from
its secret, callback URIs, and `allow_client_credentials` setting. Device
authorization requires `DEVICE_GRANT` from `semblance.oauth` in both lists
and a configured device router. See [device fixture setup](security.md#sign-in-and-exercise-credential-failures).

With an `OIDCProvider`, a successful device-code exchange includes an `id_token`
when the approved grant includes `openid`. The ID token identifies the approved
user, uses the requesting client's ID as its audience, and has the configured
access-token lifetime. Device ID tokens omit the `nonce` claim. Verify the token
with the issuing provider and the requesting client ID. Device exchanges
without `openid` and OAuth-only issuers omit the ID token.

UserInfo uses the [shared Bearer header grammar](security.md#protect-a-route)
and requires a user access token with `openid`. A valid user access token
without that scope gets HTTP 403 `insufficient_scope` with `scope="openid"` in
the Bearer challenge. Service tokens and expired or unrecognized tokens get
HTTP 401 `invalid_token`. Requests without a bearer credential get HTTP 401 with
a bare Bearer challenge. [OpenID Connect UserInfo errors](https://openid.net/specs/openid-connect-core-1_0.html#UserInfoError)

Set `OAuthPolicy.client_authentication_methods` to choose the authentication
methods accepted by the issuer: `client_secret_basic`, `client_secret_post`,
and `none`. A registration can narrow that list with its own
`client_authentication_methods`. By default, confidential clients accept Basic
and form credentials while public clients accept `none`. Public clients cannot
use a secret, and confidential clients cannot use `none`. OpenAPI form fields
are included only when the issuer accepts that form of authentication.

### Discovery and response formats

Discovery routes are opt-in. `OAuthDiscoveryConfig` generates metadata from the
router's paths, enabled grants, authentication methods, and registered scopes.
It can also add provider-specific fields and either derive endpoint URLs from
the request (including an ASGI `root_path`) or use a fixed public issuer URL:

```python
from semblance.oauth_http import OAuthDiscoveryConfig, OAuthPaths

discovery = OAuthDiscoveryConfig(
    paths=("/.well-known/oauth-authorization-server/oidc",),
    issuer_path="/oidc",
    additional_metadata={"provider_feature": ["local-testing"]},
)
app.include_router(
    create_oauth_router(
        issuer,
        paths=OAuthPaths("/oidc/authorize", "/oidc/token", "/oidc/revoke"),
        discovery=discovery,
    )
)
```

Set `issuer_url="https://auth.example.test/tenant"` when the public issuer URL
differs from the request host. `paths` can contain multiple metadata endpoints
that return the same generated document. Reserved OAuth fields are generated by
the router and cannot be replaced through `additional_metadata`.
Use `endpoint_base_url="https://auth.example.test"` when generated endpoint
URLs also need a public host or path prefix. If a provider owns its authorization
route, set `authorization_endpoint_url` to advertise it while the shared token
endpoint continues to handle code exchange.

For a provider with a different JSON body, pass typed
`OAuthResponseFormatter` values for tokens and errors. Each formatter pairs a
serializer with its JSON Schema, so the wire response and OpenAPI document stay
aligned. The router continues to set OAuth status codes, `Cache-Control`, and
`WWW-Authenticate`; formatters customize only response bodies. The same options
are available on `create_client_credentials_router`.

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
to simulate automatic denial. If the policy sets `refresh_scope="offline_access"`,
requesting that scope during authorization enables refresh tokens. Refresh
tokens rotate by default; set `rotate_refresh_tokens=False` to keep the same
token on refresh. Set `refresh_absolute_ttl` with rotation enabled to cap the
session lifetime even when individual refreshes extend its idle lifetime.
Serve the browser app and mock from the same origin or configure CORS.

With an `OIDCProvider` and the `openid` scope, `prompt=none` requests silent
authentication. Fixture login authenticates the user separately for each
authorization request, so a silent request returns `login_required` without
showing a form. With `auto_approve=False`, it returns `access_denied`.
Combining `none` with another prompt value returns `invalid_request`.
The router sends these errors and the caller's `state` to the validated callback.
Requests with other prompt values use the configured authorization flow.
[OpenID Connect authorization requests](https://openid.net/specs/openid-connect-core-1_0.html#AuthRequest)

Pass `redirect_uri` on the authorize request when the client has more than one
distinct registered callback. A client with one distinct callback can omit it.

By default, authorization errors return `error`, `error_description`, and any
supplied `state` to a verified callback. Unverified callbacks receive an error
response at the authorize endpoint. If `authorization_error` is supplied, its
response handles authorization and consent errors directly, including errors
that could otherwise redirect to a verified callback. The OpenAPI document
describes the authorization query parameters and the token and revocation forms.

Use the [Foundry adapter](foundry.md) for Palantir's Multipass paths and
defaults or the [Databricks adapter](databricks.md) for workspace OAuth.

## Test OAuth and OIDC expiry

Install `semblance[oidc]` to issue signed tokens. By default, `OAuthEngine`
uses monotonic time for in-memory grant and token lifetimes. `OIDCProvider`
uses Unix epoch time for JWT timestamps. In a fixture, drive both clocks from
one elapsed-time value and add a fixed epoch to the provider clock.

```python
from semblance.oauth import OAuthEngine
from semblance.oidc import OIDCProvider

elapsed = 0.0
epoch_start = 1_700_000_000


def elapsed_time() -> float:
    return elapsed


def epoch_time() -> float:
    return epoch_start + elapsed


provider = OIDCProvider("http://testserver", "fixture-api", clock=epoch_time)
engine = OAuthEngine(clients, policy, clock=elapsed_time, oidc=provider)
```

Use your fixture's client registrations and policy for `clients` and `policy`.
For `FoundryMockConfig` and `DatabricksMockConfig`, pass `oauth_clock=elapsed_time`
and `oauth_oidc=provider` alongside the adapter's `oauth_clients`. Issue tokens
at a whole elapsed second so the engine deadline and JWT expiry align. The
provider writes `iat` and `exp` as whole epoch seconds. Advance `elapsed` before
the next request or verification. At the exact expiry deadline, the token is
expired.

`engine.resolve_access_token()` requires an active in-memory token and a valid
JWT when OIDC is enabled. If the clocks diverge, the engine rejects the token
as soon as either check fails. `provider.verify_access()` uses the JWT and the
provider's clock and signing keys. Exercise grant revocation through the engine
and signing-key retirement through the provider.

## Configuration reference

`OAuthEngine` holds the client registrations and in-memory grants. `OAuthPolicy`
sets issuer-wide lifetimes and capabilities; each client can narrow the grants,
authentication methods, and scopes it may use.

### Issuer policy

| `OAuthPolicy` option | Default | Effect |
|---|---:|---|
| `access_token_ttl` | required | Lifetime in seconds for access tokens. |
| `code_ttl` | required | Lifetime in seconds for authorization codes. |
| `refresh_idle_ttl` | required | Refresh-token idle lifetime in seconds. |
| `refresh_grace` | required | Seconds a used rotating refresh token remains valid for retry; reuse after this window revokes the grant. |
| `refresh_scope` | `None` | Scope that enables refresh tokens when requested during authorization, commonly `offline_access`. |
| `rotate_refresh_tokens` | `True` | Replace a refresh token after use. Set `False` to reuse it until its original deadline. |
| `refresh_absolute_ttl` | `None` | Maximum refresh-session age in seconds; requires rotation and must be at least `refresh_idle_ttl`. |
| `allow_refresh_scope_in_client_credentials` | `True` | Accept the refresh scope in client-credentials requests (it is removed from the access token). Set `False` to reject it. |
| `grant_types` | `client_credentials`, `authorization_code`, and `refresh_token` | Add `DEVICE_GRANT` to enable device authorization. `refresh_token` requires `authorization_code` or `DEVICE_GRANT`. |
| `client_authentication_methods` | Basic, form, and `none` | Issuer methods: `client_secret_basic`, `client_secret_post`, and `none`. |

The four lifetime arguments are required. The default grant and authentication
method sets above are intersected with each client's capabilities.

### Client registration

| `ClientRegistration` option | Default | Effect |
|---|---:|---|
| `client_id` | required | Identifier sent to the OAuth endpoints. |
| `client_secret` | `None` | A secret makes the client confidential; `None` creates a public client. |
| `redirect_uris` | `()` | Exact HTTP(S) callback URIs for authorization-code clients. |
| `scopes` | `None` | Allowed scope list and defaults for authorization requests with no requested scopes. If set, requested resource scopes outside the list are rejected; if omitted, requested scopes are not restricted by the registration. The issuer's configured `refresh_scope` is handled separately and can be requested even when it is absent from this list. |
| `allow_client_credentials` | `True` | Enables client credentials for a confidential client when `grant_types` is inferred. |
| `grant_types` | inferred | Optional per-client grant allow-list. A secret enables inferred client credentials when allowed, and a registered callback enables inferred authorization code and refresh. Device authorization requires an explicit `DEVICE_GRANT` entry. |
| `client_authentication_methods` | inferred | Optional per-client method allow-list. Defaults to Basic and form for confidential clients, and `none` for public clients. |

Public clients must use `none`; confidential clients must use a secret
authentication method. Clients cannot use grants or authentication methods
that the issuer has disabled.

### HTTP router

| `create_oauth_router` option | Default | Effect |
|---|---:|---|
| `paths` | `/oauth/authorize`, `/oauth/token`, `/oauth/revoke` | Set provider-specific authorization, token, and revocation paths with `OAuthPaths`. |
| `auto_approve` | `True` | Approve immediately if no consent page is supplied; set `False` to return `access_denied` for valid authorization requests. |
| `consent_page` | `None` | Render interactive consent using an `OAuthConsentRequest`. The transaction is browser-bound, one-use, and expires after five minutes. |
| `consent_path` | `/oauth/consent` | Path receiving the consent form. |
| `include_authorize` | `True` | Add the authorization endpoint when the issuer enables authorization code. |
| `include_revoke` | `True` | Add the token revocation endpoint. |
| `realm` | `semblance` | Realm used in HTTP Basic authentication challenges. |
| `basic_auth_form_encoded` | `True` | Decode HTTP Basic client credentials using form-url-encoding rules; set `False` for raw Latin-1 credentials. |
| `authorization_error` | `None` | Optional provider-specific response callback for authorize and consent errors. When supplied, its response takes precedence over built-in redirects to verified callbacks. |
| `consent_store` | new store per router | Share an `OAuthConsentStore` when multiple routers serve the same issuer. |
| `discovery` | `None` | Add OAuth authorization-server metadata routes. |
| `token_response_formatter` | standard OAuth JSON | Customize the token JSON response and its OpenAPI schema. |
| `error_response_formatter` | standard OAuth JSON | Customize OAuth error JSON and its OpenAPI schema. |

`OAuthPaths` accepts literal, distinct paths. `create_client_credentials_router`
is available when an adapter only needs client credentials; it supports a
custom token path, discovery, and response formatters.

### Discovery and response formats

`OAuthDiscoveryConfig` requires one or more distinct metadata `paths`. Its
`issuer_path` defaults to `/`; set `issuer_url` for a fixed public issuer URL,
`endpoint_base_url` for a public host or path prefix, and
`authorization_endpoint_url` when an adapter owns the browser authorization
route. Add provider fields through `additional_metadata`; generated OAuth
fields cannot be replaced.

An `OAuthResponseFormatter` pairs a serializer for a `TokenSet` or `OAuthError`
with a JSON Schema mapping. The schema is used in OpenAPI, while the router
continues to control protocol status codes, cache headers, and authentication
challenges.

For a complete fictional provider that combines custom paths, discovery,
interactive consent, a protected route, and a custom error body, see the
[custom provider example](../examples/custom_oauth_provider.md).
