"""A local OAuth client credentials simulator. Run with uvicorn examples.oauth.app:app."""

from pydantic import BaseModel

from semblance import SemblanceAPI
from semblance.oauth import ClientRegistration, OAuthEngine, OAuthPolicy
from semblance.oauth_http import create_oauth_router

issuer = OAuthEngine(
    clients=(ClientRegistration("local-service", "example-secret"),),
    policy=OAuthPolicy(
        access_token_ttl=300, code_ttl=120, refresh_idle_ttl=3600, refresh_grace=30
    ),
)
api = SemblanceAPI()


class Query(BaseModel):
    pass


class Item(BaseModel):
    name: str


@api.get("/items", input=Query, output=list[Item], oauth=issuer, list_count=2)
def items() -> None:
    pass


app = api.as_fastapi()
app.include_router(create_oauth_router(issuer))
