import assert from "node:assert/strict";

import { build } from "esbuild";
import { chromium } from "playwright";

const origin = process.argv[2];
const clientId = "test-osdk-browser";
const scope = "api:use-ontologies-read";
const authorizePath = "/multipass/api/oauth2/authorize";
const tokenPath = "/multipass/api/oauth2/token";
const revokePath = "/multipass/api/oauth2/revoke_token";
const ontologyPath = "/api/v2/ontologies";

if (origin === "--bundle") {
  await build({
    bundle: true,
    platform: "browser",
    outfile: process.argv[3],
    stdin: {
      resolveDir: process.cwd(),
      loader: "ts",
      contents: `
        import { createPublicOauthClient } from "@osdk/oauth";

        Object.assign(window, {
          auth: createPublicOauthClient(
            ${JSON.stringify(clientId)},
            window.location.origin,
            new URL("/callback", window.location.origin).href,
            { scopes: [${JSON.stringify(scope)}], tokenStorage: "localStorage" },
          ),
        });
      `,
    },
  });
  process.exit(0);
}

const channel = process.env.SEMBLANCE_CHROMIUM_CHANNEL;
const browser = await chromium.launch(channel ? { channel } : {});
try {
  const page = await browser.newPage();
  page.setDefaultTimeout(10_000);

  await page.goto(`${origin}/app`);
  await page.waitForFunction(() => Boolean(window.auth));

  const authorizeRequest = page.waitForRequest((request) =>
    request.isNavigationRequest() && request.url().startsWith(`${origin}${authorizePath}?`)
  );
  await page.evaluate(() => { void window.auth.signIn(); });
  const authorization = new URL((await authorizeRequest).url());
  assert.equal(authorization.searchParams.get("response_type"), "code");
  assert.equal(authorization.searchParams.get("code_challenge_method"), "S256");
  assert.match(authorization.searchParams.get("code_challenge"), /^[\w-]{43}$/);
  assert.ok(authorization.searchParams.get("scope").split(" ").includes("offline_access"));

  await page.waitForURL((url) => url.origin === origin && url.pathname === "/callback");
  const callback = new URL(page.url());
  assert.ok(callback.searchParams.get("code"));
  assert.equal(callback.searchParams.get("state"), authorization.searchParams.get("state"));

  await page.waitForFunction(() => Boolean(window.auth));
  const original = await page.evaluate(() => window.auth.signIn());
  assert.ok(original.access_token);
  assert.ok(original.refresh_token);
  assert.equal(await page.evaluate(() => window.auth()), original.access_token);
  const readOntologies = async (token) => {
    const response = await page.request.get(`${origin}${ontologyPath}`, {
      headers: { Authorization: `Bearer ${token}` },
    });
    assert.equal(response.status(), 200);
    assert.deepEqual((await response.json()).data.map(({ apiName }) => apiName), ["acme"]);
  };
  await readOntologies(original.access_token);

  const rotated = await page.evaluate(() => window.auth.refresh());
  assert.ok(rotated.access_token);
  assert.ok(rotated.refresh_token);
  assert.notEqual(rotated.access_token, original.access_token);
  assert.notEqual(rotated.refresh_token, original.refresh_token);
  await readOntologies(rotated.access_token);

  const revocation = page.waitForResponse((response) => response.url() === `${origin}${revokePath}`);
  await page.evaluate(() => window.auth.signOut());
  assert.equal((await revocation).status(), 200);
  assert.equal(await page.evaluate(() => window.auth.getTokenOrUndefined()), undefined);
  assert.equal(await page.evaluate(() => window.localStorage.length), 0);

  for (const token of [original, rotated]) {
    const access = await page.request.get(`${origin}${ontologyPath}`, {
      headers: { Authorization: `Bearer ${token.access_token}` },
    });
    assert.equal(access.status(), 401);
    const refresh = await page.request.post(`${origin}${tokenPath}`, {
      form: { client_id: clientId, grant_type: "refresh_token", refresh_token: token.refresh_token },
    });
    assert.equal(refresh.status(), 400);
    assert.equal((await refresh.json()).error, "invalid_grant");
  }
} finally {
  await browser.close();
}
