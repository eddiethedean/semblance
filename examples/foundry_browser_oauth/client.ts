import { createPublicOauthClient } from "@osdk/oauth";

const clientId = "local-osdk-browser";
const readScope = "api:use-ontologies-read";
const auth = createPublicOauthClient(
  clientId,
  window.location.origin,
  new URL("/callback", window.location.origin).href,
  {
    scopes: [readScope, "offline_access"],
    tokenStorage: "localStorage",
  },
);

type SessionToken = Awaited<ReturnType<typeof auth.signIn>>;

declare global {
  interface Window {
    auth: typeof auth;
    oauthDemo: { status: string; tokens?: SessionToken };
  }
}

const status = document.querySelector<HTMLElement>("#status");
const data = document.querySelector<HTMLElement>("#ontology-data");
const demo = { status: "ready" } as Window["oauthDemo"];

window.auth = auth;
window.oauthDemo = demo;

function setStatus(value: string): void {
  demo.status = value;
  if (status) status.textContent = value;
}

async function readOntology(accessToken: string): Promise<void> {
  const response = await fetch("/api/v2/ontologies", {
    headers: { Authorization: `Bearer ${accessToken}` },
  });
  if (!response.ok) {
    throw new Error(`Ontology request returned HTTP ${response.status}`);
  }
  const body = await response.json();
  if (data) {
    data.textContent = JSON.stringify(
      body.data.map((ontology: { apiName: string }) => ontology.apiName),
      null,
      2,
    );
  }
}

async function showSession(tokens: SessionToken): Promise<void> {
  demo.tokens = tokens;
  setStatus("signed-in");
  try {
    await readOntology(tokens.access_token);
  } catch (error) {
    setStatus(error instanceof Error ? error.message : "Ontology request failed");
  }
}

document.querySelector("#sign-in")?.addEventListener("click", () => {
  void auth.signIn();
});

document.querySelector("#refresh")?.addEventListener("click", async () => {
  try {
    await showSession(await auth.refresh());
  } catch (error) {
    setStatus(error instanceof Error ? error.message : "Refresh failed");
  }
});

document.querySelector("#sign-out")?.addEventListener("click", async () => {
  try {
    await auth.signOut();
    demo.tokens = undefined;
    if (data) data.textContent = "[]";
    setStatus("signed-out");
  } catch (error) {
    setStatus(error instanceof Error ? error.message : "Sign-out failed");
  }
});

const callback = new URLSearchParams(window.location.search);
if (window.location.pathname === "/callback" && callback.has("error")) {
  setStatus(`sign-in-denied: ${callback.get("error")}`);
} else if (window.location.pathname === "/callback" && callback.has("code")) {
  void auth.signIn().then(showSession).catch((error: unknown) => {
    setStatus(error instanceof Error ? error.message : "Sign-in failed");
  });
} else {
  const accessToken = auth.getTokenOrUndefined();
  if (accessToken) {
    demo.tokens = { access_token: accessToken } as SessionToken;
    setStatus("signed-in");
    void readOntology(accessToken).catch((error: unknown) => {
      setStatus(error instanceof Error ? error.message : "Ontology request failed");
    });
  } else {
    setStatus("signed-out");
  }
}
