"""Run with uvicorn examples.security_profiles.app:app on port 8000."""

from typing import Annotated

from pydantic import BaseModel

from semblance import FromInput, SemblanceAPI
from semblance.oauth import ClientRegistration, OAuthEngine, OAuthPolicy
from semblance.oauth_http import create_oauth_router
from semblance.oauth_login import OAuthLoginConfig, OAuthTestUser
from semblance.security import (
    CredentialScheme,
    Principal,
    ResponseProjection,
    SecurityPolicy,
    SecurityProfile,
    oauth_verifier,
)
from semblance.security_controls import Controls, Quota

READ = "invoices:read"
WRITE = "invoices:write"
SCOPES = (READ, WRITE)

issuer = OAuthEngine(
    (
        ClientRegistration(
            "invoice-browser",
            redirect_uris=("http://127.0.0.1:9000/callback",),
            scopes=SCOPES,
        ),
        ClientRegistration("blue-seed", "local-test-secret", scopes=SCOPES),
        ClientRegistration("red-seed", "local-test-secret", scopes=SCOPES),
    ),
    OAuthPolicy(
        access_token_ttl=60,
        code_ttl=120,
        refresh_idle_ttl=3600,
        refresh_grace=5,
        refresh_scope="offline_access",
    ),
)
login = OAuthLoginConfig(
    (
        OAuthTestUser("alice", "hello-alice"),
        OAuthTestUser("blue-admin", "hello-admin"),
        OAuthTestUser("bob", "hello-bob"),
    )
)


class Empty(BaseModel):
    pass


class InvoiceInput(BaseModel):
    id: str = ""
    tenant: str
    amount: int
    internal_reference: str


class InvoiceSummary(BaseModel):
    id: str
    amount: int


class Invoice(BaseModel):
    id: Annotated[str, FromInput("id")]
    tenant: Annotated[str, FromInput("tenant")]
    amount: Annotated[int, FromInput("amount")]
    internal_reference: Annotated[str, FromInput("internal_reference")]


reader = SecurityPolicy(
    requirements=(("issuer",),),
    scopes=frozenset({READ}),
    tenant_field="tenant",
    conceal=True,
    response_projections=(
        ResponseProjection(Invoice, roles=frozenset({"admin"})),
        ResponseProjection(InvoiceSummary),
    ),
)
writer = SecurityPolicy(
    requirements=(("issuer",),),
    scopes=frozenset({WRITE}),
    roles=frozenset({"admin"}),
    tenant_field="tenant",
    conceal=True,
)
profile = SecurityProfile(
    principals={
        principal.subject: principal
        for principal in (
            Principal("alice", tenant="blue", scopes=frozenset({READ})),
            Principal("blue-admin", tenant="blue", roles=frozenset({"admin"})),
            Principal("bob", tenant="red", scopes=frozenset({READ})),
            Principal(
                "blue-seed", kind="service", tenant="blue", roles=frozenset({"admin"})
            ),
            Principal(
                "red-seed", kind="service", tenant="red", roles=frozenset({"admin"})
            ),
        )
    },
    schemes={"issuer": CredentialScheme("oauth", verifier=oauth_verifier(issuer))},
    default=reader,
    operations={"POST /invoices": writer, "PATCH /invoices/{id}": writer},
    controls=Controls(
        quotas=(
            Quota(limit=4, window=10, key="subject", operations=("GET /invoices",)),
        )
    ),
)
api = SemblanceAPI(seed=12, stateful=True, security_profile=profile)


@api.get("/invoices", input=Empty, output=list[Invoice])
def read_invoices() -> None:
    pass


@api.get("/invoices/{id}", input=Empty, output=Invoice)
def read_invoice() -> None:
    pass


@api.post("/invoices", input=InvoiceInput, output=Invoice)
def create_invoice() -> None:
    pass


@api.patch("/invoices/{id}", input=InvoiceInput, output=Invoice)
def patch_invoice() -> None:
    pass


app = api.as_fastapi()
app.include_router(create_oauth_router(issuer, login=login))
