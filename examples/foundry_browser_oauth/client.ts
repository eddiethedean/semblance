import { createPublicOauthClient } from "@osdk/oauth";

const clientId = "local-osdk-browser";
const readScope = "api:use-ontologies-read";
const home = new URL("/", window.location.origin).href;
const auth = createPublicOauthClient(
  clientId,
  window.location.origin,
  new URL("/callback", window.location.origin).href,
  {
    loginPage: home,
    postLoginPage: home,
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
const signIn = document.querySelector<HTMLButtonElement>("#sign-in")!;
const refresh = document.querySelector<HTMLButtonElement>("#refresh")!;
const signOut = document.querySelector<HTMLButtonElement>("#sign-out")!;
const demo: Window["oauthDemo"] = { status: "ready" };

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

function updateControls(busy: boolean): void {
  signIn.disabled = busy || Boolean(demo.tokens);
  refresh.disabled = busy || !demo.tokens;
  signOut.disabled = busy || !demo.tokens;
}

async function runAction(action: () => Promise<void>, fallback: string): Promise<void> {
  updateControls(true);
  try {
    await action();
  } catch (error) {
    setStatus(error instanceof Error ? error.message : fallback);
  } finally {
    updateControls(false);
  }
}

signIn.addEventListener("click", () => {
  void runAction(async () => {
    await showSession(await auth.signIn());
  }, "Sign-in failed");
});

refresh.addEventListener("click", () => {
  void runAction(async () => {
    const tokens = await auth.refresh();
    if (!tokens) {
      setStatus("Refresh returned no session");
      return;
    }
    await showSession(tokens);
  }, "Refresh failed");
});

signOut.addEventListener("click", () => {
  void runAction(async () => {
    await auth.signOut();
    demo.tokens = undefined;
    if (data) data.textContent = "[]";
    setStatus("signed-out");
  }, "Sign-out failed");
});

async function initialize(): Promise<void> {
  const callback = new URLSearchParams(window.location.search);
  if (window.location.pathname === "/callback" &&
      (callback.has("code") || callback.has("error"))) {
    try {
      const tokens = await auth.signIn();
      if (tokens) {
        await showSession(tokens);
      } else if (callback.has("error")) {
        setStatus(`sign-in-denied: ${callback.get("error")}`);
      }
    } catch (error) {
      if (!callback.has("error")) throw error;
      setStatus(`sign-in-denied: ${callback.get("error")}`);
    } finally {
      // OSDK 1.16.0 leaves the completed PKCE handshake in session storage.
      window.sessionStorage.removeItem(`@osdk/oauth : refresh : ${clientId}`);
      window.history.replaceState({}, "", home);
    }
    return;
  }

  // The access token lives in memory. Restore it from the stored refresh token
  // before enabling sign-out. A fresh browser has no refresh token.
  const tokens = await auth.refresh().catch(() => undefined);
  if (tokens) {
    await showSession(tokens);
  } else {
    setStatus("signed-out");
  }
}

void runAction(initialize, "Sign-in failed");
