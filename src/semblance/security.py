"""Opt-in credentials, authorization, and audit for local API simulations."""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
from collections import deque
from collections.abc import Awaitable, Callable, Collection, Mapping
from dataclasses import dataclass, field, replace
from inspect import isawaitable
from sys import maxsize
from threading import RLock
from time import monotonic
from types import MappingProxyType
from typing import Any, Literal, NoReturn

from fastapi import APIRouter, FastAPI, Request
from fastapi.dependencies.models import Dependant
from fastapi.encoders import jsonable_encoder
from fastapi.security.base import SecurityBase
from pydantic import BaseModel, ValidationError

from semblance._routing import api_routes, dependency_graph, dependency_scopes
from semblance.authorization import authorization_credential
from semblance.oauth import OAuthEngine
from semblance.security_controls import ControlDenied, Controls, ControlsRuntime


@dataclass(frozen=True)
class Principal:
    """A fixture identity and its grants. Identifiers are safe to use in audit."""

    subject: str
    kind: Literal["user", "service", "anonymous"] = "user"
    tenant: str | None = None
    scopes: frozenset[str] | None = None
    roles: frozenset[str] = frozenset()
    groups: frozenset[str] = frozenset()
    resource_grants: frozenset[str] = frozenset()
    client_ids: frozenset[str] = frozenset()
    delegated_subjects: frozenset[str] = frozenset()

    def __post_init__(self) -> None:
        if not self.subject or (self.subject == "anonymous") != (
            self.kind == "anonymous"
        ):
            raise ValueError("A principal requires a subject distinct from anonymous")
        for attr in (
            "roles",
            "groups",
            "resource_grants",
            "client_ids",
            "delegated_subjects",
        ):
            object.__setattr__(self, attr, frozenset(getattr(self, attr)))
        if self.scopes is not None:
            object.__setattr__(self, "scopes", frozenset(self.scopes))


_ANONYMOUS = Principal("anonymous", kind="anonymous")


@dataclass(frozen=True)
class CredentialEvidence:
    """An identity verified by a credential scheme with optional grant restrictions."""

    subject: str
    credential_id: str
    scopes: frozenset[str] | None = None
    client_id: str | None = None

    def __post_init__(self) -> None:
        if self.scopes is not None:
            object.__setattr__(self, "scopes", frozenset(self.scopes))


@dataclass(frozen=True)
class FixtureCredential:
    """A test credential, where expiry is on the profile's injected clock."""

    credential_id: str
    subject: str
    secret: str = field(repr=False)
    username: str | None = None
    scopes: frozenset[str] | None = None
    client_id: str | None = None
    expires_at: float | None = None

    def __post_init__(self) -> None:
        if self.scopes is not None:
            object.__setattr__(self, "scopes", frozenset(self.scopes))


CredentialVerifier = Callable[
    [Request, "SecurityRuntime"],
    CredentialEvidence | Awaitable[CredentialEvidence | None] | None,
]


@dataclass(frozen=True)
class CredentialScheme:
    """A fixture credential scheme or an application-provided verifier."""

    kind: Literal[
        "api_key", "basic", "bearer", "oauth", "cookie", "custom", "mtls", "signature"
    ]
    name: str | None = None
    location: Literal["header", "query", "cookie"] | None = None
    credentials: tuple[FixtureCredential, ...] = ()
    verifier: CredentialVerifier | None = field(default=None, repr=False)
    openapi: Mapping[str, Any] | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        if self.kind in {"api_key", "cookie"} and not self.name:
            raise ValueError("An API key or cookie scheme requires a name")
        if (
            self.kind not in {"api_key", "basic", "bearer", "cookie"}
            and self.credentials
        ):
            raise ValueError(
                "Static credentials require an API key, Basic, bearer, or cookie scheme"
            )
        object.__setattr__(self, "credentials", tuple(self.credentials))
        if self.openapi is not None:
            object.__setattr__(self, "openapi", MappingProxyType(dict(self.openapi)))

    def location_name(self) -> tuple[Literal["header", "query", "cookie"], str] | None:
        if self.kind in {"basic", "bearer", "oauth"}:
            return ("header", "Authorization")
        if self.name is not None:
            return (
                self.location or ("cookie" if self.kind == "cookie" else "header"),
                self.name,
            )
        return None

    def schema(self) -> dict[str, Any] | None:
        if self.openapi is not None:
            return dict(self.openapi)
        if self.kind in {"api_key", "cookie"}:
            where = self.location_name()
            assert where is not None
            location, name = where
            return {"type": "apiKey", "in": location, "name": name}
        if self.kind in {"bearer", "basic", "oauth"}:
            return {
                "type": "http",
                "scheme": "basic" if self.kind == "basic" else "bearer",
            }
        if self.kind == "mtls":
            return {"type": "mutualTLS"}
        return None


@dataclass(frozen=True)
class SecurityRequirement:
    """Require all listed schemes. Set subject and client schemes for delegation."""

    schemes: tuple[str, ...]
    subject_scheme: str | None = None
    client_scheme: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "schemes", tuple(self.schemes))
        if len(set(self.schemes)) != len(self.schemes):
            raise ValueError("A combined requirement cannot repeat a credential scheme")
        if self.subject_scheme is not None and self.subject_scheme not in self.schemes:
            raise ValueError("The subject scheme must belong to its requirement")
        if self.client_scheme is not None and (
            self.subject_scheme is None
            or self.client_scheme == self.subject_scheme
            or self.client_scheme not in self.schemes
        ):
            raise ValueError("Delegation requires distinct subject and client schemes")


@dataclass(frozen=True)
class ResponseProjection:
    """An allowed response shape selected by the caller's fixture roles."""

    model: type[BaseModel]
    roles: frozenset[str] = frozenset()

    def __post_init__(self) -> None:
        object.__setattr__(self, "roles", frozenset(self.roles))


@dataclass(frozen=True)
class SecurityPolicy:
    """An operation's credentials, grants, resource rules, and response shapes.

    Each requirement is an alternative. Within a requirement, every scheme
    must succeed. An empty tuple inside requirements explicitly allows anonymous.
    Set project_whole_response to project a native adapter's JSON envelope
    as a single object across all responses for the operation.
    """

    requirements: tuple[SecurityRequirement | tuple[str, ...], ...] = ()
    scopes: frozenset[str] = frozenset()
    roles: frozenset[str] = frozenset()
    groups: frozenset[str] = frozenset()
    owner_field: str | None = None
    tenant_field: str | None = None
    grant_field: str | None = None
    conceal: bool = False
    resource_check: Callable[[SecurityContext, object], bool] | None = field(
        default=None, repr=False
    )
    write_roles: Mapping[str, frozenset[str]] = field(default_factory=dict)
    response_projections: tuple[ResponseProjection, ...] = ()
    project_whole_response: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(self, "requirements", self.alternatives())
        for attr in ("scopes", "roles", "groups"):
            object.__setattr__(self, attr, frozenset(getattr(self, attr)))
        object.__setattr__(
            self,
            "write_roles",
            MappingProxyType(
                {name: frozenset(roles) for name, roles in self.write_roles.items()}
            ),
        )
        object.__setattr__(
            self, "response_projections", tuple(self.response_projections)
        )

    def alternatives(self) -> tuple[SecurityRequirement, ...]:
        return tuple(
            req if isinstance(req, SecurityRequirement) else SecurityRequirement(req)
            for req in self.requirements
        )


@dataclass(frozen=True)
class SecurityContext:
    """The authenticated request subject and the selected policy."""

    operation: str
    request_id: str | None
    principal: Principal = _ANONYMOUS
    policy: SecurityPolicy | None = None
    scopes: frozenset[str] = frozenset()
    client: Principal | None = None
    schemes: tuple[str, ...] = ()
    credential_id: str | None = None
    oauth_client_id: str | None = None
    requirement: SecurityRequirement | None = None
    verified_credentials: Mapping[str, CredentialEvidence] = field(
        default_factory=lambda: MappingProxyType({}), repr=False
    )
    _verified_scope_limits: Mapping[SecurityRequirement, frozenset[str]] = field(
        default_factory=lambda: MappingProxyType({}), repr=False
    )


@dataclass(frozen=True)
class AuditEvent:
    """A structured decision containing fixture identifiers and no credentials."""

    timestamp: float
    operation: str
    request_id: str | None
    subject: str
    tenant: str | None
    client: str | None
    schemes: tuple[str, ...]
    result: Literal["allow", "deny"]
    status: int
    reason: str
    resource: str | None = None


@dataclass(frozen=True)
class SecurityOutcome:
    """A scripted response for a test request. Success continues validation."""

    status: int
    reason: str = "simulated_security_outcome"

    def __post_init__(self) -> None:
        if self.status != 200 and not 400 <= self.status <= 599:
            raise ValueError("A security outcome requires 200 or an HTTP error status")


class SecurityError(Exception):
    """An HTTP-safe security failure that never includes credential values."""

    def __init__(
        self, status_code: int, reason: str, headers: Mapping[str, str] | None = None
    ) -> None:
        super().__init__(reason)
        self.status_code = status_code
        self.reason = reason
        self.headers = dict(headers or {})
        self.detail = {
            400: "Invalid request",
            401: "Authentication required or invalid",
            403: "Permission denied",
            404: "Not found",
            413: "Request body too large",
            414: "Request target too long",
            415: "Unsupported media type",
            429: "Rate limit exceeded",
            431: "Request headers too large",
        }.get(status_code, "Request rejected")


class _BearerScopeError(SecurityError):
    """A verifier recognized the token but requires an additional scope."""

    def __init__(self) -> None:
        super().__init__(
            403,
            "insufficient_scope",
            {"WWW-Authenticate": 'Bearer error="insufficient_scope"'},
        )


PreAuthHook = Callable[[Request, str], Awaitable[None] | None]
PostAuthHook = Callable[[Request, SecurityContext], Awaitable[None] | None]


@dataclass(frozen=True)
class SecurityProfile:
    """Reusable settings. Each app owns a separate SecurityRuntime.

    Set audit_history_limit to retain the newest events in each runtime, or
    pass zero to disable retention. The default retains the full history.
    """

    principals: Mapping[str, Principal] = field(default_factory=dict)
    schemes: Mapping[str, CredentialScheme] = field(default_factory=dict)
    default: SecurityPolicy | None = None
    operations: Mapping[str, SecurityPolicy] = field(default_factory=dict)
    controls: Controls | None = None
    scenarios: Mapping[str, tuple[SecurityOutcome, ...]] = field(default_factory=dict)
    clock: Callable[[], float] = field(default=monotonic, repr=False)
    audit: Callable[[AuditEvent], None] | None = field(default=None, repr=False)
    before_auth: PreAuthHook | None = field(default=None, repr=False)
    after_auth: PostAuthHook | None = field(default=None, repr=False)
    audit_history_limit: int | None = field(default=None, kw_only=True)

    def __post_init__(self) -> None:
        limit = self.audit_history_limit
        if limit is not None and (type(limit) is not int or not 0 <= limit <= maxsize):
            raise ValueError(
                "audit_history_limit must be an integer between 0 and sys.maxsize, or None"
            )
        principals = dict(self.principals)
        for name, principal in principals.items():
            if name != principal.subject or principal.kind == "anonymous":
                raise ValueError("Fixture principals must be keyed by subject")
        for principal in principals.values():
            if any(
                subject not in principals for subject in principal.delegated_subjects
            ):
                raise ValueError("Delegation must refer to registered fixture subjects")
        schemes = dict(self.schemes)
        for name, scheme in schemes.items():
            if not name:
                raise ValueError("A credential scheme requires a nonempty identifier")
            _check_fixture_credentials(scheme, principals, scheme.credentials)
        operations = {
            _normalized_operation(op): policy for op, policy in self.operations.items()
        }
        scenarios = {
            _normalized_operation(op): tuple(outcomes)
            for op, outcomes in self.scenarios.items()
        }
        if len(operations) != len(self.operations) or len(scenarios) != len(
            self.scenarios
        ):
            raise ValueError("Security profile operation keys must be unique")
        policies = (
            *operations.values(),
            *((self.default,) if self.default is not None else ()),
        )
        for policy in policies:
            for requirement in policy.alternatives():
                if any(scheme not in schemes for scheme in requirement.schemes):
                    raise ValueError(
                        "An operation policy refers to an unknown credential scheme"
                    )
        for attr, mapping in (
            ("principals", principals),
            ("schemes", schemes),
            ("operations", operations),
            ("scenarios", scenarios),
        ):
            object.__setattr__(self, attr, MappingProxyType(mapping))

    def policy_for(self, operation: str) -> SecurityPolicy | None:
        return self.operations.get(_normalized_operation(operation), self.default)

    def require(self, operation: str) -> Callable[[Request], Principal]:
        """Select a configured policy for use with FastAPI Depends or Security."""
        operation = _normalized_operation(operation)
        if operation not in self.operations:
            raise ValueError(f"{operation}: no operation policy is configured")
        selection = _PolicySelection(self, operation)

        def verify(request: Request) -> Principal:
            context = getattr(request.state, "security_context", None)
            selected = getattr(request.state, "_semblance_policy", None)
            runtime = getattr(request.state, "_semblance_verified_runtime", None)
            installed = (
                getattr(request.app.state, "security_runtime", None),
                getattr(request.app.state, "security", None),
            )
            if (
                not isinstance(runtime, SecurityRuntime)
                or runtime.profile is not self
                or not any(runtime is engine for engine in installed)
            ):
                raise SecurityError(500, "operation_policy_wiring")
            if (
                not isinstance(context, SecurityContext)
                or context.operation != operation
                or not isinstance(selected, _PolicySelection)
                or selected.profile is not self
                or selected.operation != operation
            ):
                raise SecurityError(500, "operation_policy_wiring")
            policy = selected.effective_policy()
            if context.policy != policy or not runtime._operation_granted(
                context, policy
            ):
                raise SecurityError(500, "operation_policy_wiring")
            return context.principal

        verify._semblance_policy = selection  # type: ignore[attr-defined]
        return verify


def require_oauth(router: APIRouter) -> Callable[..., Awaitable[Principal]]:
    """Require a live OAuth access token and any scopes declared with Security."""
    from semblance._oauth_dependency import OAuthGuard

    return OAuthGuard(router)


@dataclass(frozen=True)
class _PolicySelection:
    profile: SecurityProfile
    operation: str
    scopes: frozenset[str] = frozenset()

    def validate(self, profile: SecurityProfile | None, operation: str) -> None:
        if self.profile is not profile or self.operation != operation:
            raise TypeError(
                f"{operation}: use the configured security profile and its matching operation key"
            )
        self.effective_policy()

    def effective_policy(self) -> SecurityPolicy:
        policy = self.profile.operations[self.operation]
        if not self.scopes:
            return policy
        alternatives = policy.alternatives()
        scoped_schemes = {
            name
            for name, scheme in self.profile.schemes.items()
            if scheme.kind in {"oauth", "bearer"}
            or (scheme.schema() or {}).get("type") in {"oauth2", "openIdConnect"}
        }
        if not alternatives or any(
            not scoped_schemes.intersection(requirement.schemes)
            for requirement in alternatives
        ):
            raise TypeError(
                f"{self.operation}: every credential alternative must enforce OAuth scopes"
            )
        return replace(policy, scopes=policy.scopes | self.scopes)


def _policy_selection(graph: Dependant, operation: str) -> _PolicySelection | None:
    selections = [
        replace(selection, scopes=frozenset(dependency_scopes(node)))
        for node in dependency_graph(graph)
        if isinstance(
            selection := getattr(node.call, "_semblance_policy", None), _PolicySelection
        )
    ]
    if len(selections) > 1:
        raise TypeError(
            f"{operation}: declare one Semblance operation policy dependency"
        )
    return selections[0] if selections else None


def _requires_resource(policy: SecurityPolicy | None) -> bool:
    return policy is not None and any(
        value is not None
        for value in (
            policy.owner_field,
            policy.tenant_field,
            policy.grant_field,
            policy.resource_check,
        )
    )


def _guard_requirements(
    graph: Dependant,
) -> tuple[dict[str, Any], dict[str, list[str]]]:
    schemas: dict[str, Any] = {}
    requirements: dict[str, list[str]] = {}
    for node in dependency_graph(graph):
        guard = node.call
        if not isinstance(guard, SecurityBase) or not getattr(
            guard, "auto_error", True
        ):
            continue
        name = guard.scheme_name
        schema = jsonable_encoder(guard.model, by_alias=True, exclude_none=True)
        if name in schemas and schemas[name] != schema:
            raise TypeError(f"conflicting OpenAPI security scheme {name!r}")
        schemas[name] = schema
        scopes = (
            dependency_scopes(node)
            if schema["type"] in {"oauth2", "openIdConnect"}
            else []
        )
        requirements[name] = sorted(set(requirements.get(name, ())) | set(scopes))
    return schemas, requirements


def _and_requirements(
    policy: dict[str, list[str]], guards: dict[str, list[str]]
) -> dict[str, list[str]]:
    return {
        name: sorted(set(policy.get(name, ())) | set(guards.get(name, ())))
        for name in dict.fromkeys((*policy, *guards))
    }


def _patch_guard_security(operation: dict[str, Any], graph: Dependant) -> None:
    declared = operation.get("security")
    if not declared or "x-semblance-security" in operation:
        return
    _, required = _guard_requirements(graph)
    nested_optional: set[str] = set()
    for dependency in graph.dependencies:
        for node in dependency_graph(dependency):
            guard = node.call
            if (
                node is not dependency
                and isinstance(guard, SecurityBase)
                and not getattr(guard, "auto_error", True)
            ):
                nested_optional.add(guard.scheme_name)
    nested_optional.difference_update(required)
    # Each OpenAPI alternative has to include all required FastAPI guards.
    alternatives = [
        _and_requirements(requirement, required)
        for requirement in declared
        if requirement.keys() - required.keys()
    ]
    # A parent dependency can require a credential from an optional guard.
    fallback = [item for item in alternatives if item.keys() & nested_optional]
    if not fallback:
        operation["security"] = [required, *alternatives]
        return
    opt_in = [item for item in alternatives if not item.keys() & nested_optional]
    operation["security"] = [
        *fallback,
        *(_and_requirements(choice, item) for choice in fallback for item in opt_in),
    ]


def _normalized_operation(operation: str) -> str:
    method, sep, template = operation.partition(" ")
    if not sep or not method or not template.startswith("/"):
        raise ValueError("An operation requires an HTTP method and a path template")
    return f"{method.upper()} {template}"


def _check_fixture_credentials(
    scheme: CredentialScheme,
    principals: Mapping[str, Principal],
    credentials: tuple[FixtureCredential, ...],
) -> None:
    if len({c.credential_id for c in credentials}) != len(credentials):
        raise ValueError("Each fixture credential ID must be unique within its scheme")
    matches = set()
    for credential in credentials:
        if (
            not credential.credential_id
            or not credential.secret
            or credential.subject not in principals
        ):
            raise ValueError(
                "A fixture credential requires an ID, secret, and registered subject"
            )
        if scheme.kind == "basic" and not credential.username:
            raise ValueError("A fixture Basic credential requires a username")
        match = (
            credential.username if scheme.kind == "basic" else None,
            credential.secret,
        )
        if match in matches:
            raise ValueError("Credentials in a scheme must be unambiguous")
        matches.add(match)


def _request_values(
    request: Request, location: Literal["header", "query", "cookie"], name: str
) -> list[str]:
    if location == "header":
        return request.headers.getlist(name)
    if location == "query":
        return request.query_params.getlist(name)
    # Cookie parsing normally collapses duplicate names.
    return [
        value.strip()
        for header in request.headers.getlist("cookie")
        for pair in header.split(";")
        for key, sep, value in (pair.partition("="),)
        if sep and key.strip() == name
    ]


def _wire_credentials(request: Request, scheme: CredentialScheme) -> list[str]:
    where = scheme.location_name()
    if where is None:
        return []
    values = _request_values(request, *where)
    if scheme.kind in {"basic", "bearer", "oauth"}:
        expected = "basic" if scheme.kind == "basic" else "bearer"
        credentials = []
        for header in values:
            credential = authorization_credential(header, expected)
            if credential is not None:
                credentials.append(credential)
        return credentials
    return values


def _basic(value: str) -> tuple[str, str] | None:
    try:
        decoded = base64.b64decode(value, validate=True).decode("utf-8")
    except (UnicodeError, ValueError, binascii.Error):
        return None
    username, sep, password = decoded.partition(":")
    return (username, password) if sep else None


def oauth_verifier(issuer: OAuthEngine) -> CredentialVerifier:
    """Link active OAuth access tokens to identities in a security profile."""

    def resolve(
        request: Request, runtime: SecurityRuntime
    ) -> CredentialEvidence | None:
        values = _wire_credentials(request, CredentialScheme("oauth"))
        if not values:
            return None
        if len(values) != 1:
            raise SecurityError(401, "ambiguous_credentials")
        token = issuer.resolve_access_token(values[0])
        if token is None:
            raise SecurityError(401, "invalid_credential")
        principal = runtime.profile.principals.get(token.subject)
        if principal is None or (principal.kind == "user") != token.user_authenticated:
            raise SecurityError(401, "invalid_credential")
        return CredentialEvidence(
            token.subject, token.credential_id, frozenset(token.scopes), token.client_id
        )

    return resolve


def _read_resource(resource: object, name: str) -> object:
    if isinstance(resource, Mapping):
        return resource.get(name)
    return getattr(resource, name, None)


def _has_grant(principal: Principal, resource: object, name: str) -> bool:
    value = _read_resource(resource, name)
    return isinstance(value, str) and value in principal.resource_grants


def _scope_intersection(*values: frozenset[str] | None) -> frozenset[str]:
    limits = [frozenset(value) for value in values if value is not None]
    return limits[0].intersection(*limits[1:]) if limits else frozenset()


class SecurityRuntime:
    """Per-instance verifier, credential lifecycle, and authorization evaluator."""

    def __init__(self, profile: SecurityProfile) -> None:
        self.profile = profile
        self.controls = (
            ControlsRuntime(profile.controls, clock=profile.clock)
            if profile.controls is not None
            else None
        )
        self._lock = RLock()
        self._events: deque[AuditEvent] = deque(maxlen=profile.audit_history_limit)
        self._scenario_indices: dict[str, int] = {}
        self._credentials: dict[str, tuple[FixtureCredential, ...]] = {
            name: scheme.credentials for name, scheme in profile.schemes.items()
        }

    @property
    def audit_events(self) -> tuple[AuditEvent, ...]:
        with self._lock:
            return tuple(self._events)

    def reset(self) -> None:
        """Restore fixture credentials, quotas, scripted outcomes, and the audit log."""
        with self._lock:
            self._events.clear()
            self._scenario_indices.clear()
            self._credentials = {
                name: scheme.credentials
                for name, scheme in self.profile.schemes.items()
            }
        if self.controls is not None:
            self.controls.reset()

    def revoke_credential(self, scheme: str, credential_id: str) -> None:
        with self._lock:
            self._credentials[scheme] = tuple(
                entry
                for entry in self._credentials[scheme]
                if entry.credential_id != credential_id
            )

    def rotate_credential(self, scheme: str, credential: FixtureCredential) -> None:
        with self._lock:
            others = tuple(
                entry
                for entry in self._credentials[scheme]
                if entry.credential_id != credential.credential_id
            )
            updated = (*others, credential)
            _check_fixture_credentials(
                self.profile.schemes[scheme], self.profile.principals, updated
            )
            self._credentials[scheme] = updated

    def _record(
        self,
        ctx: SecurityContext,
        status: int,
        reason: str,
        *,
        resource: str | None = None,
    ) -> None:
        event = AuditEvent(
            self.profile.clock(),
            ctx.operation,
            ctx.request_id,
            ctx.principal.subject,
            ctx.principal.tenant,
            ctx.client.subject if ctx.client else ctx.oauth_client_id,
            ctx.schemes,
            "allow" if status < 400 else "deny",
            status,
            reason,
            resource,
        )
        with self._lock:
            self._events.append(event)
        if self.profile.audit is not None:
            self.profile.audit(event)

    def control_error(
        self, request: Request, error: ControlDenied, request_id: str | None
    ) -> None:
        """Record a request bound failure that happened before route matching."""
        context = SecurityContext(f"{request.method} /", request_id)
        self._record(context, error.status, error.reason)

    def _scenario(self, ctx: SecurityContext) -> None:
        outcomes = self.profile.scenarios.get(ctx.operation, ())
        if outcomes:
            with self._lock:
                position = self._scenario_indices.get(ctx.operation, 0)
                outcome = outcomes[min(position, len(outcomes) - 1)]
                self._scenario_indices[ctx.operation] = position + 1
            if outcome.status != 200:
                raise SecurityError(outcome.status, outcome.reason)

    def _fixture(
        self, name: str, scheme: CredentialScheme, values: list[str]
    ) -> CredentialEvidence | None:
        if not values:
            return None
        if len(values) != 1:
            raise SecurityError(401, "ambiguous_credentials")
        if scheme.kind == "basic":
            pair = _basic(values[0])
            if pair is None:
                raise SecurityError(401, "invalid_credential")
            username, secret = pair
        else:
            username, secret = None, values[0]
        now = self.profile.clock()
        with self._lock:
            for credential in self._credentials[name]:
                if (
                    (scheme.kind != "basic" or credential.username == username)
                    and hmac.compare_digest(credential.secret.encode(), secret.encode())
                    and (credential.expires_at is None or now < credential.expires_at)
                ):
                    return CredentialEvidence(
                        credential.subject,
                        credential.credential_id,
                        credential.scopes,
                        credential.client_id,
                    )
        raise SecurityError(401, "invalid_credential")

    async def _evidence(
        self, request: Request, name: str, override: CredentialVerifier | None
    ) -> CredentialEvidence | None:
        scheme = self.profile.schemes[name]
        values = _wire_credentials(request, scheme)
        if len(values) > 1:
            raise SecurityError(401, "ambiguous_credentials")
        verifier = override or scheme.verifier
        if verifier is None:
            return self._fixture(name, scheme, values)
        result = verifier(request, self)
        evidence = await result if isawaitable(result) else result
        if evidence is None and values:
            raise SecurityError(401, "invalid_credential")
        if evidence is not None and evidence.subject not in self.profile.principals:
            raise SecurityError(401, "unknown_subject")
        return evidence

    def _bind(
        self,
        empty: SecurityContext,
        requirement: SecurityRequirement,
        verified: Mapping[str, CredentialEvidence],
    ) -> tuple[SecurityContext, bool]:
        subject_scheme = requirement.subject_scheme or requirement.schemes[0]
        subject = verified[subject_scheme]
        principal = self.profile.principals[subject.subject]
        client: Principal | None = None
        binding = False
        if requirement.client_scheme is not None:
            evidence = verified[requirement.client_scheme]
            client = self.profile.principals[evidence.subject]
            registration_matches = subject.client_id is not None and (
                evidence.client_id == subject.client_id
                if evidence.client_id is not None
                else subject.client_id in client.client_ids
            )
            binding = not (
                principal.kind == "user"
                and client.kind == "service"
                and registration_matches
                and principal.subject in client.delegated_subjects
                and principal.tenant == client.tenant
            )
        if any(
            evidence.subject != principal.subject
            for scheme, evidence in verified.items()
            if scheme != requirement.client_scheme
        ):
            binding = True
        scopes = _scope_intersection(
            principal.scopes,
            *(evidence.scopes for evidence in verified.values()),
            client.scopes if client is not None else None,
        )
        return SecurityContext(
            empty.operation,
            empty.request_id,
            principal,
            empty.policy,
            scopes,
            client,
            requirement.schemes,
            subject.credential_id,
            subject.client_id,
            requirement,
        ), binding

    def _challenge(
        self, policy: SecurityPolicy, *, invalid_bearer: bool = False
    ) -> dict[str, str]:
        challenges: set[str] = set()
        for requirement in policy.alternatives():
            for name in requirement.schemes:
                kind = self.profile.schemes[name].kind
                if kind in {"oauth", "bearer"}:
                    challenges.add(
                        'Bearer error="invalid_token"' if invalid_bearer else "Bearer"
                    )
                elif kind == "basic":
                    challenges.add('Basic realm="semblance"')
        return {"WWW-Authenticate": ", ".join(sorted(challenges))} if challenges else {}

    async def _resolve(
        self,
        request: Request,
        empty: SecurityContext,
        policy: SecurityPolicy,
        overrides: Mapping[str, CredentialVerifier],
    ) -> SecurityContext:
        if len(request.headers.getlist("authorization")) > 1:
            raise SecurityError(401, "ambiguous_credentials", self._challenge(policy))
        evidence_cache: dict[str, CredentialEvidence | SecurityError | None] = {}
        compatible_proofs: dict[str, CredentialEvidence] = {}
        scope_limits: dict[SecurityRequirement, frozenset[str]] = {}
        valid: list[SecurityContext] = []
        conflicts: list[SecurityContext] = []
        scope_failure: _BearerScopeError | None = None
        anonymous = False
        invalid: set[str] = set()
        for requirement in policy.alternatives():
            if not requirement.schemes:
                anonymous = True
                continue
            verified: dict[str, CredentialEvidence] = {}
            scope_errors: list[_BearerScopeError] = []
            for name in requirement.schemes:
                if name not in evidence_cache:
                    try:
                        evidence_cache[name] = await self._evidence(
                            request, name, overrides.get(name)
                        )
                    except SecurityError as exc:
                        evidence_cache[name] = exc
                    except ControlDenied as exc:
                        evidence_cache[name] = SecurityError(
                            exc.status, exc.reason, exc.headers
                        )
                evidence = evidence_cache[name]
                if isinstance(evidence, _BearerScopeError):
                    scope_errors.append(evidence)
                elif isinstance(evidence, SecurityError):
                    if (
                        evidence.reason == "ambiguous_credentials"
                        or evidence.status_code != 401
                    ):
                        raise evidence
                    invalid.add(name)
                elif evidence is not None:
                    verified[name] = evidence
            if len(verified) == len(requirement.schemes):
                ctx, mismatch = self._bind(empty, requirement, verified)
                (conflicts if mismatch else valid).append(ctx)
                if not mismatch:
                    compatible_proofs.update(verified)
                    scope_limits[requirement] = ctx.scopes
            elif scope_errors and len(verified) + len(scope_errors) == len(
                requirement.schemes
            ):
                scope_failure = scope_errors[0]
        if valid:
            subjects = {
                (x.principal.subject, x.client.subject if x.client else None)
                for x in valid
            }
            if len(subjects) != 1:
                raise SecurityError(401, "ambiguous_principal", self._challenge(policy))
            chosen = next(
                (ctx for ctx in valid if self._operation_granted(ctx, policy)), valid[0]
            )
            return replace(
                chosen,
                verified_credentials=MappingProxyType(compatible_proofs),
                _verified_scope_limits=MappingProxyType(scope_limits),
            )
        if conflicts:
            # Capture verified identities before reporting a failed binding.
            request.state.security_context = conflicts[0]
            raise SecurityError(403, "credential_binding_mismatch")
        if scope_failure is not None:
            raise scope_failure
        accepted = {
            name
            for name, evidence in evidence_cache.items()
            if isinstance(evidence, (CredentialEvidence, _BearerScopeError))
        }
        if anonymous and not invalid and not accepted:
            return empty
        reason = "invalid_credential" if invalid else "missing_credential"
        invalid_bearer = any(
            self.profile.schemes[name].kind in {"oauth", "bearer"}
            and _wire_credentials(request, self.profile.schemes[name])
            for name in invalid
        ) and not any(
            self.profile.schemes[name].kind in {"oauth", "bearer"} for name in accepted
        )
        raise SecurityError(
            401, reason, self._challenge(policy, invalid_bearer=invalid_bearer)
        )

    async def authenticate(
        self,
        request: Request,
        operation: str,
        *,
        request_id: str | None = None,
        verifiers: Mapping[str, CredentialVerifier] | None = None,
        _selection: _PolicySelection | None = None,
    ) -> SecurityContext:
        """Run request guards, identify the caller, and check operation grants."""
        operation = _normalized_operation(operation)
        request.state._semblance_verified_runtime = None
        request.state._semblance_policy = _selection
        policy: SecurityPolicy | None
        if _selection is not None:
            _selection.validate(self.profile, operation)
            policy = _selection.effective_policy()
        else:
            policy = self.profile.policy_for(operation)
        ctx = SecurityContext(operation, request_id, policy=policy)
        request.state.security_context = ctx
        try:
            if self.controls is not None:
                await self.controls.guard(request, operation)
            if self.profile.before_auth is not None:
                before = self.profile.before_auth(request, operation)
                if isawaitable(before):
                    await before
            self._scenario(ctx)
            if policy is not None:
                ctx = await self._resolve(request, ctx, policy, verifiers or {})
                request.state.security_context = ctx
            if self.controls is not None:
                self.controls.throttle(
                    request,
                    operation,
                    subject=ctx.principal.subject
                    if ctx.principal.kind != "anonymous"
                    else None,
                    tenant=ctx.principal.tenant,
                    credential=ctx.credential_id,
                )
            if self.profile.after_auth is not None:
                after = self.profile.after_auth(request, ctx)
                if isawaitable(after):
                    await after
            if policy is not None and not self._operation_granted(ctx, policy):
                headers = {}
                if self._non_scope_grants_satisfied(ctx, policy) and any(
                    self.profile.schemes[name].kind in {"oauth", "bearer"}
                    for name in ctx.verified_credentials
                ):
                    headers["WWW-Authenticate"] = 'Bearer error="insufficient_scope"'
                raise SecurityError(403, "missing_operation_grant", headers)
        except ControlDenied as exc:
            self._record(ctx, exc.status, exc.reason)
            raise SecurityError(exc.status, exc.reason, exc.headers) from None
        except SecurityError as exc:
            self._record(request.state.security_context, exc.status_code, exc.reason)
            if policy is not None and exc.status_code == 401 and not exc.headers:
                raise SecurityError(401, exc.reason, self._challenge(policy)) from None
            raise
        self._record(ctx, 200, "operation_allowed")
        request.state._semblance_verified_runtime = self
        return ctx

    @classmethod
    def _operation_granted(cls, ctx: SecurityContext, policy: SecurityPolicy) -> bool:
        return policy.scopes <= ctx.scopes and cls._non_scope_grants_satisfied(
            ctx, policy
        )

    @staticmethod
    def _non_scope_grants_satisfied(
        ctx: SecurityContext, policy: SecurityPolicy
    ) -> bool:
        return (
            policy.roles <= ctx.principal.roles
            and policy.groups <= ctx.principal.groups
            and (
                not policy.response_projections
                or any(
                    shape.roles <= ctx.principal.roles
                    for shape in policy.response_projections
                )
            )
        )

    def visible(self, ctx: SecurityContext, *, resource: object) -> bool:
        """Test resource access without leaking individual filter decisions."""
        policy = ctx.policy
        if policy is None:
            return True
        principal = ctx.principal
        return (
            (
                policy.owner_field is None
                or _read_resource(resource, policy.owner_field) == principal.subject
            )
            and (
                policy.tenant_field is None
                or (
                    principal.tenant is not None
                    and _read_resource(resource, policy.tenant_field)
                    == principal.tenant
                )
            )
            and (
                policy.grant_field is None
                or _has_grant(principal, resource, policy.grant_field)
            )
            and (policy.resource_check is None or policy.resource_check(ctx, resource))
        )

    def read_context(
        self, ctx: SecurityContext, operation: str
    ) -> SecurityContext | None:
        """Apply a read policy within the grants of the verified credentials."""
        policy = self.profile.policy_for(operation)
        if policy is None:
            return replace(ctx, operation=operation, policy=None)
        empty = SecurityContext(operation, ctx.request_id, policy=policy)
        alternatives = policy.alternatives()
        proofs = ctx.verified_credentials
        relevant_proof = False
        for required in alternatives:
            if not required.schemes:
                continue
            evidence = {
                name: proofs[name] for name in required.schemes if name in proofs
            }
            relevant_proof |= bool(evidence)
            if len(evidence) != len(required.schemes):
                continue
            reader, mismatch = self._bind(empty, required, evidence)
            if mismatch or reader.principal != ctx.principal:
                continue
            if reader.client is not None and reader.client != ctx.client:
                continue
            reader = replace(
                reader,
                client=ctx.client,
                verified_credentials=MappingProxyType(evidence),
            )
            if not self._operation_granted(reader, policy):
                continue
            required_schemes = set(evidence)
            uncovered = required_schemes.copy()
            combined_scopes = reader.scopes
            for verified, limit in ctx._verified_scope_limits.items():
                if not policy.scopes <= limit:
                    continue
                if required_schemes.issubset(verified.schemes):
                    return replace(reader, scopes=reader.scopes & limit)
                if uncovered.intersection(verified.schemes):
                    uncovered.difference_update(verified.schemes)
                    combined_scopes &= limit
            if not uncovered:
                return replace(reader, scopes=combined_scopes)
        if (
            not relevant_proof
            and any(not required.schemes for required in alternatives)
            and self._operation_granted(empty, policy)
        ):
            return empty
        return None

    def authorize(
        self,
        ctx: SecurityContext,
        *,
        resource: object | None = None,
        fields: Collection[str] | None = None,
        resource_id: str | None = None,
    ) -> None:
        """Check a resource and any explicitly requested write fields."""
        policy = ctx.policy
        if policy is None:
            return
        if resource_id is None and resource is not None:
            candidate = _read_resource(resource, "id")
            if isinstance(candidate, (str, int)):
                # An input model can carry user-supplied identifiers. Record a
                # stable fingerprint so a value that matches a secret stays private.
                digest = hashlib.sha256(str(candidate).encode()).hexdigest()[:24]
                resource_id = f"id:{digest}"
        if not self._operation_granted(ctx, policy):
            status, reason = 403, "missing_operation_grant"
        elif resource is not None and not self.visible(ctx, resource=resource):
            status, reason = (404 if policy.conceal else 403), "resource_denied"
        elif fields and any(
            name in policy.write_roles
            and not (policy.write_roles[name] & ctx.principal.roles)
            for name in fields
        ):
            status, reason = 403, "write_field_denied"
        else:
            if resource is not None or fields:
                self._record(ctx, 200, "resource_allowed", resource=resource_id)
            return
        self.reject(ctx, status, reason, resource_id=resource_id)

    def reject(
        self,
        ctx: SecurityContext,
        status: int,
        reason: str,
        *,
        resource_id: str | None = None,
    ) -> NoReturn:
        """Audit a native resource denial and raise a provider-neutral error."""
        self._record(ctx, status, reason, resource=resource_id)
        raise SecurityError(status, reason)

    def project(
        self, ctx: SecurityContext, value: Any, *, items_field: str | None = None
    ) -> Any:
        """Validate and return a configured response shape without restoring omitted fields."""
        policy = ctx.policy
        if policy is None or not policy.response_projections:
            return value
        projection = next(
            (
                shape
                for shape in policy.response_projections
                if shape.roles <= ctx.principal.roles
            ),
            None,
        )
        if projection is None:
            self._record(ctx, 403, "missing_response_projection")
            raise SecurityError(403, "missing_response_projection")
        if items_field is not None:
            data = (
                value.model_dump(by_alias=True)
                if isinstance(value, BaseModel)
                else dict(value)
            )
            items = _read_resource(value, items_field)
            data[items_field] = self.project(ctx, items)
            return data
        if isinstance(value, (list, tuple)):
            return [self.project(ctx, item) for item in value]
        fields: dict[str, Any] = {}
        for field_name, field_info in projection.model.model_fields.items():
            alias = field_info.validation_alias or field_info.alias
            validation_key = alias if isinstance(alias, str) else field_name
            for candidate in (field_name, validation_key):
                exists = (
                    candidate in value
                    if isinstance(value, Mapping)
                    else hasattr(value, candidate)
                )
                if exists:
                    fields[validation_key] = _read_resource(value, candidate)
                    break
        try:
            return projection.model.model_validate(fields)
        except ValidationError:
            self.reject(ctx, 500, "invalid_response_projection")

    def openapi_security(
        self,
        app: FastAPI,
        *,
        applies_to: Callable[[str, str], bool] | None = None,
        route_templates: Mapping[tuple[str, str], str] | None = None,
    ) -> None:
        """Generate operation security metadata directly from the installed profile."""
        original = app.openapi

        def openapi() -> dict[str, Any]:
            schema = original()
            profiles: dict[str, Any] = {}
            for name, scheme in self.profile.schemes.items():
                generated = scheme.schema()
                if generated is not None:
                    profiles[name] = generated
            schemas = schema.setdefault("components", {}).setdefault(
                "securitySchemes", {}
            )
            for name, generated in profiles.items():
                if name in schemas and schemas[name] != generated:
                    raise TypeError(f"conflicting OpenAPI security scheme {name!r}")
                schemas[name] = generated
            routes = {
                (method, route.path_format): route
                for route in api_routes(app.routes)
                for method in route.methods or ()
            }
            for path, operations in schema.get("paths", {}).items():
                for method, operation in operations.items():
                    if method not in {
                        "get",
                        "post",
                        "put",
                        "patch",
                        "delete",
                        "head",
                        "options",
                        "trace",
                    }:
                        continue
                    verb = method.upper()
                    route = routes.get((verb, path))
                    template = (route_templates or {}).get(
                        (verb, path), route.path if route is not None else path
                    )
                    if applies_to is not None and not applies_to(verb, template):
                        continue
                    key = f"{verb} {template}"
                    selection = (
                        _policy_selection(route.dependant, key)
                        if route is not None
                        else None
                    )
                    if selection is not None:
                        selection.validate(self.profile, key)
                    policy = (
                        selection.effective_policy()
                        if selection is not None
                        else self.profile.policy_for(key)
                    )
                    if policy is None:
                        continue
                    guard_schemas, guards = (
                        _guard_requirements(route.dependant)
                        if route is not None
                        else ({}, {})
                    )
                    for name, generated in guard_schemas.items():
                        if name in schemas and schemas[name] != generated:
                            raise TypeError(
                                f"{key}: conflicting OpenAPI security scheme {name!r}"
                            )
                    alternatives = policy.alternatives()
                    requirements: list[dict[str, list[str]]] = []
                    unrepresentable: list[list[str]] = []
                    for alternative in alternatives:
                        if any(name not in profiles for name in alternative.schemes):
                            unrepresentable.append(list(alternative.schemes))
                            continue
                        requirement = {
                            name: sorted(policy.scopes)
                            if profiles[name].get("type") in {"oauth2", "openIdConnect"}
                            else []
                            for name in alternative.schemes
                        }
                        requirements.append(_and_requirements(requirement, guards))
                    if requirements:
                        operation["security"] = requirements
                    else:
                        # An empty array would clear inherited OpenAPI security.
                        operation.pop("security", None)
                    metadata: dict[str, Any] = {
                        "alternatives": [
                            list(requirement.schemes) for requirement in alternatives
                        ],
                        "scopes": sorted(policy.scopes),
                        "roles": sorted(policy.roles),
                        "groups": sorted(policy.groups),
                        "ownerField": policy.owner_field,
                        "tenantField": policy.tenant_field,
                        "protectedWriteFields": sorted(policy.write_roles),
                        "responseProjections": [
                            {
                                "roles": sorted(projection.roles),
                                "schema": projection.model.model_json_schema(
                                    mode="serialization"
                                ),
                            }
                            for projection in policy.response_projections
                        ],
                    }
                    if guards:
                        metadata["requiredGuards"] = guards
                    operation["x-semblance-security"] = metadata
                    if not alternatives:
                        metadata["denyAll"] = True
                        note = "The Semblance security policy denies all requests to this operation."
                    elif unrepresentable:
                        metadata["unrepresentableAlternatives"] = unrepresentable
                        note = (
                            "Semblance enforces the credential alternatives in "
                            "`x-semblance-security`, including alternatives expressed "
                            "only in that extension."
                        )
                    else:
                        continue
                    description = operation.get("description") or ""
                    if not description.endswith(note):
                        operation["description"] = (
                            f"{description}\n\n{note}" if description else note
                        )
            if not schemas:
                schema["components"].pop("securitySchemes", None)
                if not schema["components"]:
                    schema.pop("components")
            return schema

        app.openapi = openapi  # type: ignore[method-assign]
