# Phase 0.12 API security simulation

**Status:** Released December 11, 2026, as three independently published packages.
See the [Phase 0.12 release record](publishing.md#phase-012-release-record) for
the release commit, workflow runs, and PyPI verification.

| Package | Previous version | Published version | Release tag |
|---|---:|---:|---|
| `semblance` | 0.11.0 | **0.12.0** | `v0.12.0` |
| `semblance-databricks` | 0.4.0 | **0.5.0** | `databricks-v0.5.0` |
| `semblance-foundry` | 0.3.0 | **0.4.0** | `foundry-v0.4.0` |

The release lets a developer configure test identities and security rules, run
an API client through the same authentication flow it expects, and reproduce the
result when credentials, permissions, or gateway conditions change. Every
supported security family is available in core and selectable in both adapters.
Each adapter also ships a profile for the documented security behavior of its
supported vendor operations.

## Starting point

Core already has static bearer credentials, an in-memory OAuth engine with
client credentials and authorization code with S256 PKCE, browser-bound consent,
refresh and revocation, optional OAuth discovery, configured pagination limits, and
route rate limits. The OAuth engine can check token scopes. The standard route
bearer check is still a pass or fail token check without a principal, action,
or resource policy. Foundry already has interactive Multipass consent and
Databricks already supports workspace service principals and browser OAuth with
refresh. Build on those flows and keep the existing entry points usable. See the
[OAuth guide](guides/oauth.md), [Foundry guide](guides/foundry.md), and
[Databricks guide](guides/databricks.md).

## Shared design

- Add a typed security profile that can be passed to `SemblanceAPI`,
  `DatabricksMockConfig`, and `FoundryMockConfig`. The profile contains
  fixture principals, credential schemes, operation policies, gateway settings,
  and scenario controls. It can specify defaults and override them for one
  operation. Use a shared evaluator through FastAPI integration points so
  adapters can retain their own routers, response formats, and request IDs.
- Resolve credentials to a principal with a stable subject, kind (user, service
  principal, or anonymous), tenant, grants, and credential identity. Represent
  scopes, roles, groups, and resource relationships separately. Keep secrets
  out of principal objects, representations, generated docs, and fixture
  exports. Keep issuer keys, signing keys, and test credentials per mock
  instance.
- Run cheap request and connection guards first, authenticate, apply quotas
  keyed by identity where configured, then authorize the action and resource
  before reading protected data or changing state. Authorize collection rows
  before pagination and enforce field rules on reads and writes. Apply the
  same rules through links, queries, ACL updates, and asynchronous operations
  that later expose results. Policies declared as protected fail closed.
- Support anonymous, alternative, and combined requirements at the operation
  level. Export representable schemes and requirements from the same policy
  to OpenAPI. Within one requirement object all schemes are required. Across
  objects any one suffices. Document object and field rules with explicit
  extensions or prose. Keep runtime enforcement authoritative.
  [OpenAPI Security Requirement Object](https://spec.openapis.org/oas/v3.2#security-requirement-object)
- For each combined requirement, configure credentials as proof of the same
  principal or assign them distinct subject and client roles. Require matching
  fixture identities for same-principal credentials. For a client acting for a
  user, use the verified token to identify the user and the OAuth client it
  was issued to. Bind the other credential to that client through its fixture
  registration. Require that client to be authorized to act for the user in
  the request tenant. In both cases, constrain the subject's grants by all
  applicable credential scopes and client restrictions. Deny a mismatched
  binding or tenant. Audit the subject and client identifiers, schemes, outcome,
  and reason with credentials redacted.
- Validate source data against the declared model before applying field rules.
  Validate the permitted fields against the selected response projection and
  serialize that projection directly. A restricted projection has no hidden
  fields, including fields that are required or have defaults in the full
  model. Use the same projections for individual records and collection items.
  Document the full and restricted response shapes in OpenAPI.
- Provide two ways to exercise a rule. Protocol mode validates real credentials,
  signatures, or TLS against local test material. Scenario mode reproduces a
  selected result for a client test. Inject a clock into token, session, replay,
  and quota state and add reset helpers for isolated scenarios. Record policy
  decisions through an in-memory audit sink or a typed callback.
- Enabling a profile is explicit. Existing `bearer_tokens=`, `oauth=`,
  `rate_limit=`, adapter `disabled` / `optional` / `strict` modes, and
  default OAuth approval retain their behavior when a profile is absent.
  Define precedence and startup errors for conflicting legacy and profile
  settings. Keep fixture token minting in the local test harness by default.
  An explicitly enabled HTTP test endpoint belongs under a simulator
  namespace and requires a local listener or an authenticated control plane.

## Core capabilities

| Work package | Required behavior for 0.12.0 |
|---|---|
| **A. Credentials and authentication** | Register fixture users and service principals. Verify API keys in configurable headers, query parameters, or cookies, HTTP Basic, static and opaque bearer tokens, signed JWT access tokens, and cookie sessions. Support credential rotation and revocation. Exercise missing, malformed, wrong, expired, revoked, and ambiguous credentials, with configurable provider responses. Use test-only keys and redact all credential locations. |
| **B. Authorization and filtering** | Enforce scope, role, group, owner, tenant, operation, object, and field rules. Provide allow, deny, conceal, and response filtering decisions. Exclude forbidden rows before pagination and prevent unauthorized writes. Use typed hooks for application-specific rules. Support `401` with the applicable challenge, `403` for insufficient permission, and configurable `404` concealment. [OWASP authorization](https://cheatsheetseries.owasp.org/cheatsheets/Authorization_Cheat_Sheet.html) · [RFC 6750](https://www.rfc-editor.org/rfc/rfc6750.html#section-3.1) |
| **C. Login and token lifecycle** | Extend existing consent transactions to require either fixture credentials or user selection when configured. Keep sign-in on the authorization server. Bind the test user to the single-use code, S256 exchange, token grant, and refresh chain. Exercise cancel, denial, invalid credentials, replay, expiry, logout, and session timeout. Add signed JWT access tokens and an opt-in OIDC profile with discovery, ID tokens, JWKS and key rotation, token type, issuer, audience, nonce and time checks, plus userinfo and opaque token introspection where enabled. Keep client credentials and opaque issuance usable. Add an opt-in device flow with pending, denial, expiry and polling limits for clients that require it. [OAuth security guidance](https://www.rfc-editor.org/rfc/rfc9700.html) · [OpenID Connect Core](https://openid.net/specs/openid-connect-core-1_0.html) · [RFC 7662](https://www.rfc-editor.org/rfc/rfc7662.html) · [RFC 8628](https://www.rfc-editor.org/rfc/rfc8628.html) · [JWT best practices](https://www.rfc-editor.org/rfc/rfc8725.html) |
| **D. Quotas, validation, and gateway rules** | Extend request limits with route and identity keys for requests per user, credential, tenant, or trusted client IP, plus windows, bursts, login throttles, and sensitive workflow budgets. Return configurable `429` with retry and quota metadata. Exercise oversized bodies, unsupported content types, invalid fields, IP allow/deny, and simulated gateway or upstream denial. Reuse existing request and pagination bounds where available. Add configurable header, path, query, and body limits. [OWASP API Security Top 10](https://api-security.owasp.org/editions/2023/en/0x11-t10/) · [NIST SP 800-228](https://csrc.nist.gov/pubs/sp/800/228/upd1/final) |
| **E. Browser and transport** | Configure CORS preflight and origin rules, Secure, HttpOnly and SameSite cookie attributes, session expiry, and CSRF enforcement for cookie-authenticated writes. Provide a documented local HTTPS and mTLS runner using test certificate authorities and client certificates. Exercise missing, untrusted, and expired certificates at the handshake and map a verified client certificate to a fixture principal where configured. Treat forwarded certs and IPs as verified only at an explicitly trusted proxy boundary. [OWASP CORS](https://cheatsheetseries.owasp.org/cheatsheets/CORS_Security_Cheat_Sheet.html) · [OWASP CSRF](https://cheatsheetseries.owasp.org/cheatsheets/Cross-Site_Request_Forgery_Prevention_Cheat_Sheet.html) |
| **F. Signed requests and webhooks** | Provide a signer and verifier for HTTP Message Signatures, an HMAC webhook profile that signs exact bounded body bytes, and configurable timestamp, replay, and key rotation rules. Add representative Stripe and GitHub webhook fixtures and an AWS SigV4 adapter for mock requests that need that wire format. Cover inbound verification and outbound signed deliveries, including invalid payloads, duplicate events, retry, and out-of-order delivery. Keep partner-specific signing behind a typed extension point. [RFC 9421](https://www.rfc-editor.org/rfc/rfc9421.html) · [Stripe webhooks](https://docs.stripe.com/webhooks) · [GitHub webhooks](https://docs.github.com/en/webhooks/using-webhooks/best-practices-for-using-webhooks) · [AWS SigV4](https://docs.aws.amazon.com/IAM/latest/UserGuide/reference_sigv.html) |
| **G. Audit, contracts, and tooling** | Emit structured security events with request ID, principal, action, resource, result, reason, and simulated time. Expose test assertions and reset without disclosing secrets. Document challenges, status codes, headers, and request and response shapes. Add typed hooks for credential verification, resource authorization, signing, gateway decisions, and audit. Document a runnable multi-tenant example, protocol versus scenario mode, migration from legacy flags, and adding a vendor profile. [OWASP logging](https://cheatsheetseries.owasp.org/cheatsheets/Logging_Cheat_Sheet.html) |

## Optional Python dependencies

Keep the base installs of core and both adapters on their existing dependency
sets apart from the core version upgrade. Add two core extras for the
protocols that need dedicated libraries.

| Core extra | Dependency | Feature |
|---|---|---|
| `semblance[oidc]` | `PyJWT[crypto]` | Asymmetric JWT signing and verification for access tokens and OIDC ID tokens, with public keys exposed through JWKS. [PyJWT installation](https://pyjwt.readthedocs.io/en/stable/installation.html) |
| `semblance[signatures]` | `http-message-signatures` | RFC 9421 signature header parsing, signing, and verification. [Package documentation](https://pypi.org/project/http-message-signatures/) |

Use the existing stack and Python standard library for fixture login, opaque
OAuth, API keys, Basic auth, server-side sessions, policy enforcement, quotas,
audit, HMAC webhooks, and standard AWS SigV4. Use Uvicorn and Python's `ssl`
with supplied test certificates for HTTPS and mutual TLS. If a helper for
generating test certificates ships, give it a separate extra that declares
`cryptography` directly. Keep any AWS SDK interoperability tools in test
dependencies.

Databricks and Foundry use the same core extras for their optional simulator
profiles. Document the core extra alongside the adapter install. When a profile
requires an extra that is absent, fail during configuration with the exact
install command. Load the optional libraries only when their features are
enabled.

## Databricks 0.5.0

- Extend the existing workspace OAuth routes and discovery profile. Support
  fixture-backed PATs, OAuth service principals, and user-to-machine login with
  S256 PKCE and refresh. Set the user or service principal on each grant and
  apply workspace permissions even when the token has `all-apis`. Add opt-in
  workspace device login using the documented Databricks confirmation step.
  Pin the SDK or CLI version that exercises each claimed flow and verify its
  local discovery and refresh behavior.
  [Databricks workspace authentication](https://docs.databricks.com/aws/en/security/auth/)
  · [User OAuth](https://docs.databricks.com/aws/en/dev-tools/auth/oauth-u2m)
  · [Device code](https://docs.databricks.com/aws/en/dev-tools/auth/oauth-device-code)
- Project fixture groups, workspace membership, and object ACLs into shared
  policies. Cover implemented clusters, jobs and runs, warehouses, SQL
  statements and results, secret scopes, DBFS, and permission endpoints.
  Reads and edits enforce the appropriate operation grant. Updating a mock ACL
  changes subsequent access, and running a job or statement never makes its
  result available to an unauthorized identity. Keep Databricks error codes,
  envelopes, and request IDs.
- Demonstrate shared API key and Basic policies, browser controls, mTLS,
  signed requests and webhooks, quotas, and audit in an opt-in simulation
  profile. Put wire behaviors that have no documented Databricks equivalent
  on simulator routes or gateway configuration and identify them in the
  compatibility inventory.

## Foundry 0.4.0

- Extend the existing Multipass consent flow so a developer can pick a fixture
  user or require configured test credentials before **Allow** or **Deny**.
  Attach a user or service principal to the grant and retain the documented
  Multipass paths, scopes, `offline_access` refresh rotation, and sign-out.
  Keep the current automatic and interactive consent modes usable.
  [Foundry OAuth clients](https://www.palantir.com/docs/foundry/platform-security-third-party/writing-oauth2-clients)
- Model fixture roles, projects, and ontology object and property permissions.
  Check object reads, lists, links, and query execution. Filter data before
  pagination or query output can reveal an inaccessible object or property.
  Use the supported `ExecuteQuery` operation to prove that a permitted
  identity can execute a query and a restricted identity is denied before the
  query callback runs. Return the Foundry error envelope and request ID.
  Specify the representative policies and defaults in the compatibility
  inventory.
  [Ontology permissions](https://www.palantir.com/docs/foundry/object-permissioning/ontology-permissions)
  · [Object and property security](https://www.palantir.com/docs/foundry/object-permissioning/managing-object-security)
- Demonstrate shared API key and Basic policies, browser controls, mTLS,
  signed requests and webhooks, quotas, and audit using the same simulator
  profile as core. Offer supplemental OIDC, JWT, or device features through
  simulator configuration and endpoints where Multipass parity is
  unverified.

## Implementation order

| Milestone | Deliverable | Ready when |
|---|---|---|
| **1. Policy foundation** | Core A and B, OpenAPI requirements and audit event shape from G, adapter integration points | A core route and one native route in each adapter use the same profile. Compatibility checks cover callers with no profile. |
| **2. User and service flows** | Core C and provider-specific OAuth and fixture principal integrations | Browser login, service credentials, expiry, refresh, denial, and revocation pass loopback tests for both adapters. Databricks device login passes its workspace contract and pinned client check. |
| **3. Resource enforcement** | Apply shared policies to all supported native operation families in both adapters | Two identities from different tenants exercise read, list, and field boundaries in both adapters. Foundry checks allowed and denied query execution. Core and Databricks check supported writes that succeed for an authorized identity and leave fixture state intact when denied. |
| **4. Gateway and signed traffic** | Core D through F, complete the opt-in profiles in both adapters, finish G | Each control has end-to-end coverage in core and a shared integration suite that runs against both adapter factories. TLS and signatures have real protocol checks in addition to scripted outcomes. |
| **5. Release preparation** | Guides, runnable examples, per-operation compatibility inventory, release notes, builds, and installed-package checks | All acceptance and release gates below pass for the three target versions. |

## Acceptance and release gates

- **Shared end to end scenario.** Run a two-tenant invoices API. Alice signs in
  through PKCE and gets `200` when she reads her invoice. The response omits
  private fields that are required or defaulted in the full model. An
  authorized reader gets `200` with their values. Alice's token is denied a
  cross-tenant read and an admin write. The client refreshes after expiry,
  handles revocation and the configured `429` retry, and can correlate the
  results with redacted audit events.
- **Combined credentials.** Require a client certificate and a user token.
  Verify that a registered client with permission to act for Alice can make
  an allowed request. Exercise a token issued to a different client, a matching
  client barred from the requested tenant, and an action the client is allowed
  to take that falls outside Alice's token scopes. Check that each request is
  denied and the audit records both verified identities where available. Cover
  anonymous, missing, invalid, and insufficient credentials separately.
- **Adapter authorization.** Exercise workspace isolation on Databricks jobs or
  SQL. Verify a permitted Databricks ACL update changes subsequent access and
  a denied update leaves the ACL as it was. Exercise Foundry object and link
  visibility. Run the same supported Foundry query with two identities and
  assert that the authorized caller gets the expected result while the denied
  caller receives a permissions error without invoking the query callback.
- **Contract and SDK gates.** Run core unit and HTTP tests and both adapters'
  unit, golden and contract suites. Preserve the existing
  `databricks-sdk==0.57.0`, `foundry-platform-sdk==1.101.0`, and
  `@osdk/oauth@1.16.0` regression checks unless an intentional upgrade is
  documented. Add a pinned Databricks device-capable client or CLI and Foundry
  Chromium fixture-login coverage. Run against loopback with deterministic
  fixtures and clocks. Contract mismatches and missing required SDK coverage
  block release. Audit secrets tests cover headers, bodies, query strings,
  cookies, exceptions, and fixture export.
- **Document the security boundary.** Ship guides, runnable examples, and an
  inventory with upstream source, verification date, and contract test for
  each native compatibility claim. Label simulator controls and scripted
  responses so users can distinguish them from verification using a real
  protocol. Use local test keys, test certificates, and fixtures throughout.
- **Prepare all three artifacts.** Update the three versions and changelogs,
  and set both adapters to `semblance>=0.12.0,<1.0`. Run the supported Python
  matrix, lint and type checks, strict docs build, security checks, wheel and
  sdist validation, and clean installations from built artifacts. Confirm the
  final adapter wheels resolve and work with the exact 0.12.0 core wheel.
- **Verify optional installs.** In clean environments, verify that the base
  wheels import and run the default flows for all three packages without the
  optional libraries. Verify each core extra separately and both together
  against the built wheels. Exercise each optional protocol through core and
  both adapters, and check that configuring a feature without its extra
  produces a clear setup error.
- **Publish core first.** Semblance 0.12.0 was published and verified from
  PyPI before the Databricks 0.5.0 and Foundry 0.4.0 tags were pushed.
  All three GitHub releases and clean PyPI installs were verified.
  See the [release record](publishing.md#phase-012-release-record).
