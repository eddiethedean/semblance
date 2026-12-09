import assert from "node:assert/strict";
import { resolve } from "node:path";
import { fileURLToPath } from "node:url";

import { build } from "esbuild";
import { chromium } from "playwright";

const origin = process.argv[2];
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

if (origin === "--bundle") {
  await build({
    bundle: true,
    entryPoints: [exampleClient],
    nodePaths: [resolve(directory, "node_modules")],
    outfile: process.argv[3],
    platform: "browser",
  });
  process.exit(0);
}

const channel = process.env.SEMBLANCE_CHROMIUM_CHANNEL;
const browser = await chromium.launch(channel ? { channel } : {});
try {
  const deniedPage = await browser.newPage();
  deniedPage.setDefaultTimeout(10_000);
  await deniedPage.goto(`${origin}/`);
  await deniedPage.getByRole("button", { name: "Sign in" }).click();
  await deniedPage.waitForURL((url) => url.pathname === authorizePath);
  const deniedRequest = new URL(deniedPage.url());
  assert.equal(deniedRequest.searchParams.get("code_challenge_method"), "S256");
  assert.ok(deniedRequest.searchParams.get("scope").split(" ").includes("offline_access"));
  await deniedPage.getByRole("heading", { name: "Authorize this application?" }).waitFor();
  await deniedPage.getByRole("button", { name: "Deny" }).click();
  await deniedPage.waitForURL((url) => url.origin === origin && url.pathname === "/callback");
  const deniedCallback = new URL(deniedPage.url());
  assert.equal(deniedCallback.searchParams.get("error"), "access_denied");
  assert.equal(
    deniedCallback.searchParams.get("state"),
    deniedRequest.searchParams.get("state"),
  );
  await deniedPage.waitForFunction(
    () => window.oauthDemo?.status === "sign-in-denied: access_denied",
  );
  assert.equal(await deniedPage.evaluate(() => window.auth.getTokenOrUndefined()), undefined);
  await deniedPage.close();

  const page = await browser.newPage();
  page.setDefaultTimeout(10_000);
  await page.goto(`${origin}/`);
  await page.getByRole("button", { name: "Sign in" }).click();
  await page.waitForURL((url) => url.pathname === authorizePath);
  const authorization = new URL(page.url());
  assert.equal(authorization.searchParams.get("response_type"), "code");
  assert.equal(authorization.searchParams.get("code_challenge_method"), "S256");
  assert.match(authorization.searchParams.get("code_challenge"), /^[\w-]{43}$/);
  assert.ok(authorization.searchParams.get("scope").split(" ").includes("offline_access"));
  await page.getByRole("heading", { name: "Authorize this application?" }).waitFor();
  await page.getByRole("button", { name: "Allow" }).click();
  await page.waitForURL((url) => url.origin === origin && url.pathname === "/callback");
  const callback = new URL(page.url());
  assert.ok(callback.searchParams.get("code"));
  assert.equal(callback.searchParams.get("state"), authorization.searchParams.get("state"));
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
} finally {
  await browser.close();
}
