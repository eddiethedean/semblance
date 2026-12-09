# Foundry OAuth browser example

This same-origin example uses the pinned `@osdk/oauth` client with the local
Foundry mock. It displays the interactive Allow/Deny consent page, signs in to
the bundled `acme` fixture, refreshes the session, and revokes it on sign-out.
It does not use Palantir credentials or contact a Foundry service.

Use Node.js 22, the version used in CI. From the repository root, install
core Semblance and the adapter from the same checkout and build the browser
bundle.

```bash
python -m pip install -e . -e packages/semblance-foundry
npm ci --prefix examples/foundry_browser_oauth
npm run build --prefix examples/foundry_browser_oauth
```

Then start the app from this directory:

```bash
cd examples/foundry_browser_oauth
python -m uvicorn app:app --host 127.0.0.1 --port 8000
```

Open [http://localhost:8000](http://localhost:8000), choose **Sign in**, and
approve the requested `api:use-ontologies-read` and `offline_access` scopes.
The app lists the bundled ontology after the callback. The mock uses a five
minute access-token lifetime for this demo. The pinned OAuth client refreshes
the session automatically, and **Refresh session** runs the same operation
manually. **Sign out** waits for an active refresh, revokes the resulting grant,
and clears local storage.

The app and OAuth endpoints share the same origin, so no CORS configuration is
needed. Keep the URL on `localhost:8000`; the callback is registered for that
address.
