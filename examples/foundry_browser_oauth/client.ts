import { createPublicOauthClient } from "@osdk/oauth";
import { OSDK116RefreshLifecycle } from "./osdk-refresh-lifecycle";

const clientId = "local-osdk-browser";
const readScope = "api:use-ontologies-read";
const home = new URL("/", window.location.origin).href;
const refreshLifecycle = new OSDK116RefreshLifecycle();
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
    oauthSession: { refresh: () => Promise<SessionToken | undefined> };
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
  if (data && demo.tokens?.access_token === accessToken) {
    data.textContent = JSON.stringify(
      body.data.map((ontology: { apiName: string }) => ontology.apiName),
      null,
      2,
    );
  }
}

function showSession(tokens: SessionToken): void {
  demo.tokens = tokens;
  setStatus("signed-in");
  void readOntology(tokens.access_token).catch((error: unknown) => {
    if (demo.tokens?.access_token === tokens.access_token) {
      setStatus(error instanceof Error ? error.message : "Ontology request failed");
    }
  });
}

class OAuthSessionController {
  private signingOut = false;
  private refreshTimer?: number;
  private activeRefresh?: Promise<SessionToken | undefined>;

  constructor() {
    auth.addEventListener("signIn", (event) => {
      refreshLifecycle.cancelScheduledRefresh(auth);
      this.scheduleRefresh(event.detail.expires_in);
      if (!this.signingOut) showSession(event.detail);
    });
    auth.addEventListener("refresh", (event) => {
      refreshLifecycle.cancelScheduledRefresh(auth);
      this.scheduleRefresh(event.detail.expires_in);
      if (!this.signingOut) showSession(event.detail);
    });
  }

  async signIn(): Promise<void> {
    await auth.signIn();
  }

  refresh(): Promise<SessionToken | undefined> {
    if (!this.activeRefresh) {
      this.activeRefresh = auth.refresh().finally(() => {
        this.activeRefresh = undefined;
      });
    }
    return this.activeRefresh;
  }

  private scheduleRefresh(expiresIn: number): void {
    window.clearTimeout(this.refreshTimer);
    this.refreshTimer = window.setTimeout(
      () => void this.refresh().catch(() => setStatus("Refresh failed")),
      Math.max(30, expiresIn - 30) * 1000,
    );
  }

  async restore(): Promise<SessionToken | undefined> {
    const tokens = await this.refresh().catch(() => undefined);
    setStatus(tokens ? "signed-in" : "signed-out");
    return tokens;
  }

  async signOut(): Promise<void> {
    this.signingOut = true;
    setStatus("signing-out");
    try {
      window.clearTimeout(this.refreshTimer);
      refreshLifecycle.cancelScheduledRefresh(auth);
      await this.activeRefresh?.catch(() => undefined);
      refreshLifecycle.cancelScheduledRefresh(auth);
      await auth.signOut();
      demo.tokens = undefined;
      if (data) data.textContent = "[]";
      setStatus("signed-out");
    } finally {
      this.signingOut = false;
    }
  }
}

const session = new OAuthSessionController();
window.oauthSession = session;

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
    await session.signIn();
  }, "Sign-in failed");
});

refresh.addEventListener("click", () => {
  void runAction(async () => {
    const tokens = await session.refresh();
    if (!tokens) {
      setStatus("Refresh returned no session");
    }
  }, "Refresh failed");
});

signOut.addEventListener("click", () => {
  void runAction(() => session.signOut(), "Sign-out failed");
});

async function initialize(): Promise<void> {
  const callback = new URLSearchParams(window.location.search);
  if (window.location.pathname === "/callback" &&
      (callback.has("code") || callback.has("error"))) {
    try {
      await session.signIn();
      if (callback.has("error")) {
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
  await session.restore();
}

void runAction(initialize, "Sign-in failed");
