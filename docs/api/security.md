# OAuth and security Python reference

These types configure an in-memory issuer or policy runtime for local testing.
The [OAuth walkthrough](../guides/oauth.md#serve-a-protected-route) serves a
protected API. The [custom provider example](../examples/custom_oauth_provider.md)
shows custom paths, discovery, interactive consent, and response serialization.
The [security profiles guide](../guides/security.md#protect-a-route) shows a
complete API-key profile.

## OAuth engine and data types

Invalid configuration raises `ValueError`. Engine methods that reject a
grant or client raise `OAuthError` with a status, error code, and description.
Token lookups use a boolean or return `None` for an inactive or unrecognized
token. Router helpers translate OAuth errors to HTTP responses.

::: semblance.oauth.OAuthEngine

::: semblance.oauth.OAuthPolicy

::: semblance.oauth.ClientRegistration

::: semblance.oauth.AuthenticatedClient

::: semblance.oauth.AuthorizationRequest

::: semblance.oauth.TokenSet

::: semblance.oauth.OAuthAccess

::: semblance.oauth.OAuthError

::: semblance.oauth.OAuthGrantType

::: semblance.oauth.OAuthClientAuthenticationMethod

::: semblance.oauth.DEVICE_GRANT

## HTTP, browser login, and OpenID Connect

Use the [HTTP router and issuer configuration tables](../guides/oauth.md#configuration-reference)
for what each option controls. For expiry testing, supply the engine and
provider clocks as shown in [the timed walkthrough](../guides/oauth.md#test-oauth-and-oidc-expiry).
Install `semblance[oidc]` before creating an `OIDCProvider`.

::: semblance.oauth_http.create_oauth_router

::: semblance.security.require_oauth

::: semblance.oauth_http.create_client_credentials_router

::: semblance.oauth_http.OAuthPaths

::: semblance.oauth_http.OAuthDiscoveryConfig

::: semblance.oauth_http.OAuthConsentRequest

::: semblance.oauth_http.OAuthConsentStore

::: semblance.oauth_http.OAuthResponseFormatter

::: semblance.oauth_device.OAuthDeviceConfig

::: semblance.oauth_login.OAuthLoginConfig

::: semblance.oauth_login.OAuthTestUser

::: semblance.oidc.OIDCProvider

## Policy, credentials, and runtime

`SecurityProfile` and `SecurityPolicy` are also available from `semblance`.
Invalid policy and credential definitions can raise `ValueError` during
construction. Runtime denials carry `SecurityError` details. See
[policy selection and HTTP responses](../guides/security.md#protect-a-route)
and [audit history](../guides/security.md#retain-audit-events).

| Policy fields | Behavior |
| --- | --- |
| `requirements` | List credential alternatives. Each alternative can require several schemes together. |
| `scopes`, `roles`, `groups` | Required grants and memberships. |
| `owner_field`, `tenant_field`, `grant_field`, `resource_check` | Identify authorization fields or evaluate a caller-supplied resource rule. |
| `conceal` | Return the resource-not-found response for qualifying access denials. |
| `write_roles` | Map field names to allowed writer roles. |
| `response_projections`, `project_whole_response` | Select role-based response models and, on native adapter operations, optionally project the entire envelope. |

| Profile fields | Behavior |
| --- | --- |
| `principals`, `schemes` | Fixture principals keyed by subject and schemes keyed by the names used in policies. |
| `default`, `operations` | Fallback and per-operation policies. Operation keys are `METHOD /path/{parameter}` route templates. |
| `controls`, `scenarios` | Request controls and ordered per-operation simulated security outcomes. |
| `clock` | Supply test time in seconds. Defaults to a monotonic clock. |
| `audit`, `audit_history_limit` | Optional audit callback and in-memory retention bound. `0` retains no events, and `None` retains the full history. |
| `before_auth`, `after_auth` | Optional sync or async request hooks around credential evaluation. |

::: semblance.security.SecurityProfile
    options:
      members:
        - require

## Native FastAPI policy hooks

Use these with a `SecurityRuntime` installed on the app, an
`APIRouter(route_class=SecurityRoute)`, and `Depends(profile.require(operation))`.
See the [native policy walkthrough](../guides/route-signatures.md#operation-policies).

::: semblance.security_adapter.SecurityRoute

::: semblance.security_adapter.authorize_resource

::: semblance.security_adapter.project_resource

### Policy types

::: semblance.security.SecurityPolicy

::: semblance.security.SecurityRequirement

::: semblance.security.Principal

::: semblance.security.CredentialScheme

::: semblance.security.FixtureCredential

::: semblance.security.CredentialEvidence

::: semblance.security.CredentialVerifier

::: semblance.security.ResponseProjection

::: semblance.security.SecurityContext

::: semblance.security.SecurityOutcome

::: semblance.security.SecurityError

::: semblance.security.AuditEvent

::: semblance.security.SecurityRuntime

::: semblance.security.oauth_verifier

## Request controls and signing

See the [gateway and signature guide](../guides/security.md#add-gateway-and-signature-checks)
for how to combine these controls. Install `semblance[signatures]` for
HTTP Message Signatures. The [webhook example](../guides/security.md#acknowledge-webhook-delivery-outcomes)
shows how to map delivery acknowledgements to receiver responses.

::: semblance.security_controls.Controls

::: semblance.security_controls.ControlsRuntime

::: semblance.security_controls.RequestLimits

::: semblance.security_controls.Cors

::: semblance.security_controls.Quota

::: semblance.security_controls.TrustedProxy

::: semblance.security_controls.TLSConfig

::: semblance.security_controls.ControlDenied

::: semblance.security_controls.BrowserSession

::: semblance.security_controls.SessionCookie

::: semblance.security_controls.SessionStore

::: semblance.security_controls.session_credential

::: semblance.security_controls.certificate_fingerprint

::: semblance.security_controls.certificate_credential

::: semblance.security_signing.SigningKey

::: semblance.security_signing.SignatureKeys

::: semblance.security_signing.SigningProof

::: semblance.security_signing.HTTPMessageSignatures

::: semblance.security_signing.SigV4

::: semblance.security_signing.WebhookSignatures

::: semblance.security_signing.WebhookQueue

::: semblance.security_signing.WebhookDelivery

::: semblance.security_signing.WebhookReceipt

::: semblance.security_signing.DeliveryAttempt
