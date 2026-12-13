# API security profiles

Use a security profile to exercise the credentials, policy decisions, and
failure responses your client expects. Each mock instance owns its profile
runtime, including audit events, scenarios, and quotas. Define fixture subjects
and use fixture-only credentials.

## Protect a route

Pass a `SecurityProfile` to `SemblanceAPI(security_profile=profile)`. Each
operation key is its HTTP method and route template. A default policy applies
where a route has no override.

| Policy selection | What the profile does |
|---|---|
| No operation override and no default | Uses an anonymous security context and skips profile credential checks and policy-specific restrictions. |
| An explicit `SecurityPolicy(requirements=((),))` | Accepts anonymous callers and applies any restrictions defined by the policy. |
| An explicit `SecurityPolicy(requirements=())` | Denies access because there are no credential alternatives. |

When no policy matches, a core route still checks any `bearer_tokens` or `oauth`
configured on that route, or its standalone [scoped OAuth guard](route-signatures.md#scoped-oauth).
With an adapter profile, configured controls such as
workspace tenancy and resource ACLs can still restrict access. Matched resource
routes still run configured request controls, scenarios, and `before_auth` and
`after_auth` hooks at their usual stages.

```python
from pydantic import BaseModel

from semblance import SemblanceAPI
from semblance.security import (
    CredentialScheme,
    FixtureCredential,
    Principal,
    SecurityPolicy,
    SecurityProfile,
)

class Query(BaseModel):
    pass

class Record(BaseModel):
    value: str

profile = SecurityProfile(
    principals={"alice": Principal("alice", tenant="acme")},
    schemes={
        "key": CredentialScheme(
            "api_key",
            name="X-Fixture-Key",
            credentials=(FixtureCredential("alice-key", "alice", "fixture-only"),),
        )
    },
    default=SecurityPolicy(requirements=(("key",),)),
)
api = SemblanceAPI(security_profile=profile)
api.get("/records", input=Query, output=Record)(lambda: None)
app = api.as_fastapi()
```

A request supplies `X-Fixture-Key: fixture-only`. The same fixture scheme
supports header, cookie, or query API keys, and the shared evaluator also
supports Basic, bearer, OAuth, certificate, and custom schemes. A requirements
tuple expresses alternatives. Names grouped inside one tuple are required
together. Use `SecurityRequirement` with a subject scheme and a client scheme
for a registered client acting for a user. Configure the fixture client and
tenant relationship before sending a client certificate alongside a user token.

Set operation-level scopes, roles, or groups, plus object owner, tenant, and
resource grant fields. A `resource_check` callback can evaluate additional
fixture attributes. Configure `ResponseProjection` models in priority order
to describe the fields each role can receive. A restricted model omits fields it
must hide, including required fields from the full model. `write_roles`
controls which identities may set specific fields.

On stateful by-ID GET, PATCH, and DELETE operations with `conceal=True`, missing
and concealed records both return HTTP 404 with `{"detail": "Not found"}` and
an `X-Request-ID` header. This response also applies when `verbose_errors=True`.
Use the request ID to find the internal audit reason, `resource_not_found` for
a missing record or `resource_denied` for a concealed one.

For bearer and OAuth schemes, HTTP 401 includes a Bearer challenge. A rejected
token adds `error="invalid_token"`. A verified bearer credential that satisfies
the other operation grants but lacks the required scopes receives HTTP 403 with
`error="insufficient_scope"` in the Bearer challenge. Role and group denials
use a plain HTTP 403. Other configured challenges, such as Basic, can appear
alongside Bearer on HTTP 401. [OAuth bearer token errors](https://www.rfc-editor.org/rfc/rfc6750.html#section-3.1)

Core application routes and profiled Foundry and Databricks resource routes use
the same header grammar for built-in Basic and Bearer credentials. Scheme names
are case-insensitive. The credential follows one or more ASCII spaces and uses
the HTTP `token68` syntax. Spaces and tabs are allowed around the field value.
Protected routes reject repeated `Authorization` fields.
[HTTP authentication syntax](https://www.rfc-editor.org/rfc/rfc9110.html#section-11.4)

The adapters' legacy auth modes use this Bearer grammar with their
provider-specific error bodies.
Strict mode requires a recognized Bearer token. Optional mode allows a missing
header, an empty field, or a well-formed Bearer value. A field containing only
spaces and tabs counts as empty. Disabled mode skips credential checks.

When an authentication alternative accepts the bearer token but still requires
another credential, the HTTP 401 challenge omits `invalid_token`. Databricks
security profiles return `insufficient_scope` when an otherwise eligible
workspace OAuth token lacks `all-apis`.

Run the two-tenant example with
`python -m uvicorn examples.security_profiles.app:app`. See the example
README for request sequences and credentials.

### Select a policy in a route declaration

Use `Depends(profile.require(operation))` to reference an operation explicitly
configured in `profile.operations`. The operation key includes the HTTP method
and declared route template, including any Starlette path converter. Existing
profile mappings continue to apply automatically. A policy dependency can
also use `Security(..., scopes=[...])` when every credential alternative can
enforce the additional OAuth scopes.

On a Semblance route, use the same profile on the API and the dependency.
For a native route, attach a runtime for that profile and use `SecurityRoute`.
See the [native and simulated example](route-signatures.md#operation-policies)
for resource authorization, response projection, and shared policy setup.

### OpenAPI security

The operation's OpenAPI `security` field lists credential alternatives it can
describe in full. An empty object (`{}`) represents an anonymous alternative.
The `x-semblance-security` extension lists every alternative and marks groups
that require additional scheme metadata in `unrepresentableAlternatives`.

For deny-all policies, Semblance sets `denyAll` in the extension. If OpenAPI
can express zero alternatives, Semblance omits the operation's `security` field
and explains the policy in the operation description. Tools that read only
standard OpenAPI fields apply any top-level `security` to those operations.

## Sign in and exercise credential failures

Pass `login=OAuthLoginConfig(...)` to `create_oauth_router`, or use the
`oauth_login` option on either adapter. Register fixture users with
`OAuthTestUser`. Set
`mode="credentials"` for a test password or `mode="picker"` for a fixture user
selection. The browser posts to the authorization server and the client
exchanges the resulting code with PKCE. The grant keeps the same subject
through refresh. Register service principal subjects for client credentials.
The [OAuth guide](oauth.md) describes the original engine and router settings.

A security profile can check OAuth through
`CredentialScheme("oauth", verifier=oauth_verifier(engine))`. Use an
`OAuthDeviceConfig` with fixture login for device authorization. Supply a
clock to drive timeout cases deterministically. To migrate a device fixture,
include `DEVICE_GRANT` from `semblance.oauth` in both `OAuthPolicy.grant_types`
and the device client's `ClientRegistration.grant_types`. Keep any other
grants that the issuer or client needs. A device-only client does not need a
redirect URI. Enable `refresh_token` separately on the issuer and client if
the device fixture needs refresh tokens. A nonempty
`OAuthDeviceConfig.allowed_client_ids` further restricts eligible clients.
Discovery and OpenAPI describe device authorization when both the issuer and
router enable it.

Use `SecurityOutcome` sequences
to script a selected failure and the runtime's audit events to assert
decisions. Opaque token minting and credential rotation can be driven by the
local test harness.

### Retain audit events

Set `SecurityProfile(audit_history_limit=1000)` to keep the newest 1,000 audit
events per app. The default (`None`) keeps the full history until reset. Set the
limit to `0` for callback-only delivery with `SecurityProfile(audit=handler,
audit_history_limit=0)`.

Each `audit_events` read returns a tuple snapshot in recording order, oldest
first. When the history reaches its limit, the next event evicts the oldest
entry. Reset clears that runtime's retained history. The `audit` callback
receives every recorded event at any limit. Callbacks run outside the history
lock, so delivery order can differ from snapshot order during concurrent requests.

## Configure the adapter profiles

| Adapter | Configuration | What the native routes can exercise |
|---|---|---|
| Databricks | `DatabricksMockConfig(security=profile, security_tenant="acme", enforce_workspace_acls=True)` | Fixture personal tokens, OAuth users and service principals, workspace tenancy, and representative cluster, job, run, and SQL warehouse ACLs. Set `oauth_login` for browser login and `oauth_device` for optional device login with confirmation. |
| Foundry | `FoundryMockConfig(security=profile, oauth_login=login)` | Multipass subjects, ontology and property visibility, lists and links, and permission checks before a query callback. Supply `FoundryProject` entries through `security_projects` for ontology membership and separate view and query roles. |

With a profile, the adapter uses the profile for its native API routes and
keeps the vendor error envelope and request ID. Leave the legacy `auth` option
at its default when supplying a profile. Without a profile, the adapter
continues to use its existing authentication mode. To verify a native bearer
credential, use an OAuth scheme without a custom verifier, register any static
`TokenGrant` with a fixture `subject`, and register the same subjects in the
profile. The adapter supplies the verifier for its configured personal and
OAuth tokens.

For Databricks device fixtures, set
`OAuthDeviceConfig(authorization_path="/oidc/v1/device/auth", verification_path="/device/verification", confirmation_required=True)`.
This config enables the issuer's device grant. Set `grant_types=(DEVICE_GRANT,)`
on each eligible `OAuthClientCredentials` registration, or include
`"refresh_token"` too if the client needs refresh. Configure fixture login
before starting the emulator. Device login is opt-in in the real platform too.
For local revocation tests, set
`oauth_simulator_revocation=True` to expose `/_semblance/oauth/revoke`.
[Databricks device authorization](https://docs.databricks.com/aws/en/dev-tools/auth/oauth-device-code)

Both device modes advertise `OAuthDeviceConfig.interval` in seconds, with a
default of five. The first poll can run immediately. While browser approval is
pending, an on-time poll returns `authorization_pending`. Each early poll
returns `slow_down` and adds five seconds to the interval for subsequent polls.
In confirmation mode, polls without a code continue on that schedule after
approval. An on-time poll without a code returns `invalid_request` and
preserves the remaining confirmation attempts. Once the browser approves, the
CLI can submit the confirmation code immediately. An incorrect code returns
`invalid_request`, and the third incorrect submission invalidates the grant.
[RFC 8628 polling](https://www.rfc-editor.org/rfc/rfc8628.html#section-3.5)

### Adapter response projections

A top-level list uses the projection model for each record. An envelope with
exactly one top-level list named `data`, `items`, `jobs`, `clusters`,
`warehouses`, `scopes`, `secrets`, or `files` projects each record in that
list and preserves the other envelope fields, including pagination metadata.

For envelopes with multiple top-level lists, use a projection model for the
entire envelope. Set `project_whole_response=True` on the operation's
`SecurityPolicy` so every page uses that model, including pages where an
optional collection is absent. Include the collections and pagination fields
clients should receive. Give each record collection a list of Pydantic models
that define the allowed record fields. Include a list-valued metadata field in
the envelope model when it is part of the response contract.

### Foundry object and link reads

The adapter checks project access before loading ontology data. Object detail,
list, and search routes also require the object type to pass the policy for
`GET /api/v2/ontologies/{ontology}/objectTypes/{objectType}`. The object-type
list honors that policy alongside its own list policy. Type detail
projections also shape the metadata returned by the type list and exposed
to query callbacks. When both type list and detail projections are
configured, the list includes the fields allowed by both projections.
Callback records use empty defaults for omitted fields.

Link traversal checks the source and target object types and the link type.
Configure the link-type policy with the key
`GET /api/v2/ontologies/{ontology}/objectTypes/{objectType}/outgoingLinkTypes/{linkType}`.
This key selects a policy for a link type record. The traversal route's own
policy continues to apply to the source and target instances. The adapter
filters instances before paginating and applies the route's response
projection. A type policy with concealment enabled uses the corresponding
Foundry not-found response. A concealed target type uses the link not-found
response.

### Foundry query authorization

Foundry applies the query's resource rules and the object list and detail
policies to the ontology view passed to a query callback. That view includes
only object and link types the caller can read. The link policy checks the
source and target of candidate relationships whose objects are visible in
that view.

Set compatible credential requirements on the primary operation and its
dependent reads. Type and instance checks use proofs already verified for
the primary request. This includes both direct reads and query callbacks.
For example, the query can accept either a key or a token with
`requirements=(("key",), ("token",))`, while object reads require both with
`requirements=(("key", "token"),)`. Send both credentials when the callback
needs those objects. Foundry combines compatible proofs already verified on
the query request. The effective read scopes are limited by the intersection
of the read credentials' scopes and the scopes of each query credential
combination used to satisfy the read. A scope removed by a jointly required
credential stays unavailable to that read.

Object read projections shape the properties available to the callback. Set a
projection on the query operation to control its result. For a Python callback
returning a dictionary, Pydantic model, or dataclass, Foundry applies the query
projection before serializing the response. A result object with a list field
such as `data` is projected as one object. A top-level list is projected item
by item. [Foundry query callbacks](foundry.md#query-callbacks)

## Add gateway and signature checks

Build `Controls` with `RequestLimits`, `Quota`, `Cors`, and
`TrustedProxy` as needed. `Controls.ip_allow` and `Controls.ip_deny` apply when an
operation runs the request guard.

| HTTP request | When IP checks run |
|---|---|
| Matched Semblance resource routes and native adapter API routes | Before profile credential checks, including when the operation has no matching policy. |
| Requests recognized by an adapter's configured OAuth provider | The adapter runs the guard before handling the provider request. |
| An operation explicitly named in a `before_authentication=True` quota | The middleware runs the guard for the configured method and path. This can cover a [separately mounted OAuth router](oauth.md#http-router). |
| FastAPI docs and OpenAPI routes, and unmatched paths | An explicitly configured operation guard can cover these requests. Ordinary routing leaves them outside the IP checks. |
| CORS preflight requests when `Cors` is configured | The CORS middleware responds before operation guards run. |

Configured `RequestLimits` apply in middleware before routing, including on
requests for docs, OpenAPI, and unmatched paths. They cover path, query, header,
and body sizes, plus allowed media types for requests with a body. When `Cors`
is configured, preflight requests end before they reach the bounds middleware.

Use a before-authentication operation quota keyed by IP for login throttling and
an identity quota for protected operations. Each quota definition in an app
keeps its own buckets. Requests with a missing key share one bucket for that
quota. Requests with the same supplied value share a bucket for that value,
including when a fixture supplies an empty string.

| Quota key | Phase | How requests are grouped |
|---|---|---|
| `route` | Before or after authentication | By operation. Every matched operation has a key. |
| `ip` | Before or after authentication | By resolved client IP. Requests without a usable peer IP share the missing-key bucket. |
| `subject` | After authentication | By authenticated subject. Anonymous requests share the missing-key bucket. |
| `tenant` | After authentication | By the principal's tenant. Requests without a tenant share the missing-key bucket. |
| `credential` | After authentication | By the credential ID. Requests without a credential ID share the missing-key bucket. |

A request that exceeds its quota receives HTTP 429. With `response_headers=True`,
the response includes `Retry-After` and rate-limit headers. The simulator treats
IPv4-mapped IPv6 addresses as IPv4 for IP filters, trusted proxies, and IP quotas.
A CIDR wholly within `::ffff:0:0/96` matches its equivalent IPv4 range. Other
IPv6 CIDRs apply to native IPv6 peers.

`SessionStore` provides cookie lifetime and CSRF verification with
`session_credential`. Use a local issuer and fixture identities when simulating
browser sessions.

Use `TLSConfig.uvicorn_options()` with supplied PEM files for HTTPS and mutual
TLS, and `certificate_credential` to resolve the verified client certificate
to a fixture principal. For a TLS termination proxy, configure its trusted
network and explicit certificate header. Keep the backend reachable only
through the configured proxy when using forwarded identity.

Install `semblance[oidc]` for `OIDCProvider`, signed JWTs, and JWKS. Install
`semblance[signatures]` for `HTTPMessageSignatures`. Install the same core
extras alongside either adapter to use these simulator profiles. Use
`WebhookSignatures` and `WebhookQueue` for local delivery, retry and duplicate
cases, and `SigV4` for the HMAC-based AWS request profile. Signing profiles use
local `SignatureKeys` and expose a credential verifier for the shared policy.
These simulator controls can protect vendor routes through an opt-in profile.

### Acknowledge webhook delivery outcomes

Use `with signatures.delivery(body, headers) as receipt` or
`async with signatures.delivery_request(request) as receipt` in the receiver.
With replay rejection enabled, the verifier holds the delivery until the
receiver exits the context, including while a slow handler is running.
The verifier raises `ControlDenied` with status 409 for a concurrent attempt.
Translate that exception to a response in a standalone FastAPI receiver.

```python
from fastapi import Response
from semblance.security_controls import ControlDenied

# Inside the receiver route.
try:
    async with signatures.delivery_request(request) as receipt:
        return await handle_delivery(request, receipt)
except ControlDenied as exc:
    return Response(status_code=exc.status, headers=exc.headers)
```

Call `receipt.allow_retry()` after a transient failure that is safe to repeat,
then exit the context normally and return a retryable status such as 503.
A normal exit without an explicit retry, an exception, or cancellation retains
duplicate rejection for at least the configured tolerance after exit. If the
clock raises during cleanup, the tolerance window starts when the verifier
next checks its replay cache with a usable clock reading.
The plain `verify` and `verify_request` methods record the delivery at
verification time. Use one of the receipt methods when the receiver needs to
signal a retry after verification.

The queue keeps a delivery's ID and exact body when it retries. The verifier
matches the authenticated delivery ID for generic HMAC fixtures and the body
for GitHub and Stripe fixtures. Signed timestamps are still checked on every
Stripe and generic HMAC attempt. A receipt only affects the delivery admitted
by its own verifier instance.
