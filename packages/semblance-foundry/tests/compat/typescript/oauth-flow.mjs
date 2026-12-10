import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { resolve } from "node:path";
import { fileURLToPath } from "node:url";

import { build } from "esbuild";
import { chromium } from "playwright";

const [mode, mockOrigin, callbackUrl] = process.argv.slice(2);
const authorizePath = "/multipass/api/oauth2/authorize";
const tokenPath = "/multipass/api/oauth2/token";
const revokePath = "/multipass/api/oauth2/revoke_token";
const ontologyPath = "/api/v2/ontologies";
const directory = fileURLToPath(new URL(".", import.meta.url));
const repository = resolve(directory, "../../../../..");
const exampleClient = resolve(
  repository,
  "examples/foundry_browser_oauth/client.ts",
);

if (mode === "--bundle") {
  await build({
    bundle: true,
    entryPoints: [exampleClient],
    nodePaths: [resolve(directory, "node_modules")],
    outfile: mockOrigin,
    platform: "browser",
  });
  process.exit(0);
}

const channel = process.env.SEMBLANCE_CHROMIUM_CHANNEL;
const browser = await chromium.launch(channel ? { channel } : {});
try {
  if (mode === "--cross-origin") {
    await crossOriginConsent(browser);
  } else if (mode === "--refresh-race") {
    await signOutWaitsForScheduledRefresh(browser, mockOrigin);
  } else if (mode === "--fixture-login") {
    await sdkFlow(browser, mockOrigin, true);
  } else {
    await sdkFlow(browser, mode);
  }
} finally {
  await browser.close();
}

async function signOutWaitsForScheduledRefresh(browser, origin) {
  const page = await browser.newPage();
  page.setDefaultTimeout(10_000);
  const button = (name) => page.getByRole("button", { name, exact: true });
  let releaseRefresh;
  let refreshStarted;
  const heldRefresh = new Promise((resolve) => {
    releaseRefresh = resolve;
  });
  const started = new Promise((resolve) => {
    refreshStarted = resolve;
  });
  let revocationStarted = false;
  let refreshRequests = 0;
  page.on("request", (request) => {
    if (request.url() === `${origin}${revokePath}`) revocationStarted = true;
  });

  await page.addInitScript(() => {
    const originalSetTimeout = window.setTimeout.bind(window);
    window.setTimeout = ((handler, delay, ...args) => {
      const shortenedDelay =
        typeof handler === "function" && typeof delay === "number" && delay >= 120_000
          ? 500
          : delay;
      return originalSetTimeout(handler, shortenedDelay, ...args);
    });
  });
  await page.route(`${origin}${tokenPath}`, async (route) => {
    const parameters = new URLSearchParams(route.request().postData() ?? "");
    if (parameters.get("grant_type") === "refresh_token") {
      refreshRequests += 1;
      refreshStarted();
      await heldRefresh;
    }
    await route.continue();
  });

  try {
    await page.goto(`${origin}/`);
    await button("Sign in").click();
    await page.waitForURL((url) => url.pathname === authorizePath);
    const authorization = new URL(page.url());
    const callbackNavigation = page.waitForRequest((request) =>
      request.isNavigationRequest() &&
      new URL(request.url()).pathname === "/callback",
    );
    await button("Allow").click();
    await callbackNavigation;
    await page.waitForURL(`${origin}/`);
    await page.waitForFunction(() => window.oauthDemo?.status === "signed-in");
    const original = await page.evaluate(() => window.oauthDemo.tokens);

    const autoRefreshResponse = page.waitForResponse(
      (response) => response.url() === `${origin}${tokenPath}`,
    );
    await started;
    await page.evaluate(() => void window.oauthSession.refresh());
    await page.waitForTimeout(100);
    assert.equal(refreshRequests, 1);
    await button("Sign out").click();
    await page.waitForFunction(() => window.oauthDemo?.status === "signing-out");
    await page.waitForTimeout(100);
    assert.equal(revocationStarted, false);

    const revocationResponsePromise = page.waitForResponse(
      (response) => response.url() === `${origin}${revokePath}`,
    );
    releaseRefresh();
    const refreshResponse = await autoRefreshResponse;
    assert.equal(refreshResponse.status(), 200);
    const rotated = await refreshResponse.json();
    assert.notEqual(rotated.refresh_token, original.refresh_token);
    const revocationResponse = await revocationResponsePromise;
    assert.equal(revocationResponse.status(), 200);
    await page.waitForFunction(() => window.oauthDemo?.status === "signed-out");

    const signedOut = await page.evaluate(() => ({
      status: window.oauthDemo?.status,
      hasToken: Boolean(window.auth.getTokenOrUndefined()),
      storageLength: window.localStorage.length,
    }));
    assert.equal(signedOut.hasToken, false, JSON.stringify(signedOut));
    assert.equal(signedOut.storageLength, 0, JSON.stringify(signedOut));

    for (const token of [original, rotated]) {
      const access = await page.request.get(`${origin}${ontologyPath}`, {
        headers: { Authorization: `Bearer ${token.access_token}` },
      });
      assert.equal(access.status(), 401);
      const refresh = await page.request.post(`${origin}${tokenPath}`, {
        form: {
          client_id: "local-osdk-browser",
          grant_type: "refresh_token",
          refresh_token: token.refresh_token,
        },
      });
      assert.equal(refresh.status(), 400);
      assert.equal((await refresh.json()).error, "invalid_grant");
    }
    assert.equal(authorization.searchParams.get("code_challenge_method"), "S256");
  } finally {
    releaseRefresh();
    await page.close();
  }
}

async function crossOriginConsent(browser) {
  const callback = new URL(callbackUrl);
  assert.notEqual(callback.origin, mockOrigin);
  const page = await browser.newPage();
  page.setDefaultTimeout(10_000);
  const verifier = "a".repeat(43);
  const challenge = createHash("sha256").update(verifier).digest("base64url");
  for (const decision of ["Allow", "Deny"]) {
    const state = `cross-origin-${decision}`;
    const authorization = new URL(authorizePath, mockOrigin);
    authorization.search = new URLSearchParams({
      client_id: "cross-origin-browser",
      redirect_uri: callback.href,
      response_type: "code",
      code_challenge: challenge,
      code_challenge_method: "S256",
      state,
    });
    await page.goto(authorization.href);
    await page.getByRole("button", { name: decision, exact: true }).click();
    await page.waitForURL((url) =>
      url.origin === callback.origin && url.pathname === callback.pathname,
    );
    assert.deepEqual(JSON.parse(await page.locator("body").innerText()), { received: true });
    const result = new URL(page.url()).searchParams;
    assert.equal(result.get("state"), state);
    if (decision === "Allow") {
      const code = result.get("code");
      assert.ok(code);
      const token = await page.request.post(`${mockOrigin}${tokenPath}`, {
        form: {
          grant_type: "authorization_code",
          client_id: "cross-origin-browser",
          redirect_uri: callback.href,
          code,
          code_verifier: verifier,
        },
      });
      assert.equal(token.status(), 200);
      assert.ok((await token.json()).access_token);
    } else {
      assert.equal(result.get("error"), "access_denied");
      assert.equal(result.has("code"), false);
    }
  }
}

async function sdkFlow(browser, origin, fixtureLogin = false) {
  const page = await browser.newPage();
  page.setDefaultTimeout(10_000);
  const errors = [];
  page.on("pageerror", (error) => errors.push(error.message));
  const button = (name) => page.getByRole("button", { name, exact: true });
  const waitForCallback = () => page.waitForRequest((request) =>
    request.isNavigationRequest() && new URL(request.url()).pathname === "/callback",
  );

  await page.goto(`${origin}/`);
  await button("Sign in").click();
  await page.waitForURL((url) => url.pathname === authorizePath);
  const deniedRequest = new URL(page.url());
  assert.equal(deniedRequest.searchParams.get("code_challenge_method"), "S256");
  assert.ok(deniedRequest.searchParams.get("scope").split(" ").includes("offline_access"));
  const deniedNavigation = waitForCallback();
  await button("Deny").click();
  const deniedCallback = new URL((await deniedNavigation).url());
  assert.equal(deniedCallback.searchParams.get("error"), "access_denied");
  assert.equal(
    deniedCallback.searchParams.get("state"),
    deniedRequest.searchParams.get("state"),
  );
  await page.waitForFunction(
    () => window.oauthDemo?.status === "sign-in-denied: access_denied",
  );
  await page.waitForURL(`${origin}/`);
  assert.equal(await page.evaluate(() => window.auth.getTokenOrUndefined()), undefined);

  // Retry in the same tab so the SDK encounters any stale state from denial.
  await button("Sign in").click();
  await page.waitForURL((url) => url.pathname === authorizePath);
  const authorization = new URL(page.url());
  assert.equal(authorization.searchParams.get("response_type"), "code");
  assert.equal(authorization.searchParams.get("code_challenge_method"), "S256");
  assert.match(authorization.searchParams.get("code_challenge"), /^[\w-]{43}$/);
  assert.ok(authorization.searchParams.get("scope").split(" ").includes("offline_access"));
  assert.notEqual(
    authorization.searchParams.get("state"),
    deniedRequest.searchParams.get("state"),
  );
  if (fixtureLogin) {
    await page.getByRole("heading", { name: "Simulated sign-in" }).waitFor();
    const transaction = await page.locator('input[name="transaction"]').inputValue();
    const rejected = await page.request.post(`${origin}/multipass/api/oauth2/consent`, {
      form: { transaction, decision: "allow", subject: "alice", password: "wrong" },
    });
    assert.equal(rejected.status(), 400);
    await page.getByLabel("Test username").fill("alice");
    await page.getByLabel("Test password").fill("local-test-password");
  }
  const allowedNavigation = waitForCallback();
  await button("Allow").click();
  const callback = new URL((await allowedNavigation).url());
  assert.ok(callback.searchParams.get("code"));
  assert.equal(callback.searchParams.get("state"), authorization.searchParams.get("state"));
  await page.waitForURL(`${origin}/`);
  await page.waitForFunction(() => window.oauthDemo?.status === "signed-in");

  const original = await page.evaluate(() => window.oauthDemo.tokens);
  assert.ok(original.access_token);
  assert.ok(original.refresh_token);
  await page.waitForFunction(() =>
    document.querySelector("#ontology-data")?.textContent?.includes("acme"),
  );
  const listed = await page.locator("#ontology-data").textContent();
  assert.deepEqual(JSON.parse(listed), ["acme"]);

  const advanced = await page.request.post(
    `${origin}/__test/advance-clock?seconds=301`,
  );
  assert.equal(advanced.status(), 200);
  const expired = await page.request.get(`${origin}${ontologyPath}`, {
    headers: { Authorization: `Bearer ${original.access_token}` },
  });
  assert.equal(expired.status(), 401);

  const refreshResponse = page.waitForResponse(
    (response) => response.url() === `${origin}${tokenPath}`,
  );
  await page.getByRole("button", { name: "Refresh session" }).click();
  assert.equal((await refreshResponse).status(), 200);
  await page.waitForFunction(
    (accessToken) => window.oauthDemo?.tokens?.access_token !== accessToken,
    original.access_token,
  );
  const rotated = await page.evaluate(() => window.oauthDemo.tokens);
  assert.ok(rotated.access_token);
  assert.ok(rotated.refresh_token);
  assert.notEqual(rotated.access_token, original.access_token);
  assert.notEqual(rotated.refresh_token, original.refresh_token);
  const ontology = await page.request.get(`${origin}${ontologyPath}`, {
    headers: { Authorization: `Bearer ${rotated.access_token}` },
  });
  assert.equal(ontology.status(), 200);
  assert.deepEqual((await ontology.json()).data.map(({ apiName }) => apiName), ["acme"]);

  const restoration = page.waitForResponse(
    (response) => response.url() === `${origin}${tokenPath}`,
  );
  await page.reload();
  assert.equal((await restoration).status(), 200);
  await page.waitForFunction(() => window.oauthDemo?.status === "signed-in");
  const restored = await page.evaluate(() => window.oauthDemo.tokens);
  assert.ok(restored.access_token);
  assert.ok(restored.refresh_token);
  assert.notEqual(restored.refresh_token, rotated.refresh_token);

  const revocation = page.waitForResponse(
    (response) => response.url() === `${origin}${revokePath}`,
  );
  await page.getByRole("button", { name: "Sign out" }).click();
  assert.equal((await revocation).status(), 200);
  await page.waitForFunction(() => window.oauthDemo?.status === "signed-out");
  const signedOut = await page.evaluate(() => ({
    status: window.oauthDemo?.status,
    hasToken: Boolean(window.auth.getTokenOrUndefined()),
    storageLength: window.localStorage.length,
  }));
  assert.equal(signedOut.hasToken, false, JSON.stringify(signedOut));
  assert.equal(signedOut.storageLength, 0, JSON.stringify(signedOut));

  for (const token of [original, rotated, restored]) {
    const access = await page.request.get(`${origin}${ontologyPath}`, {
      headers: { Authorization: `Bearer ${token.access_token}` },
    });
    assert.equal(access.status(), 401);
    const refresh = await page.request.post(`${origin}${tokenPath}`, {
      form: {
        client_id: "local-osdk-browser",
        grant_type: "refresh_token",
        refresh_token: token.refresh_token,
      },
    });
    assert.equal(refresh.status(), 400);
    assert.equal((await refresh.json()).error, "invalid_grant");
  }
  assert.deepEqual(errors, []);
}
