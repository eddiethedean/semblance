# Two tenant invoice simulator

From the repository root, install core and start the example on loopback.

```bash
python -m pip install -e .
python -m uvicorn examples.security_profiles.app:app --host 127.0.0.1 --port 8000 --no-access-log
```

In a second terminal, run the scenario. It starts a callback listener on
`127.0.0.1:9000` and opens the local authorization page. Enter `alice` and
`hello-alice`, then choose **Allow**.

```bash
python -m examples.security_profiles.client
```

The script seeds invoices using two fixture service principals. Alice exchanges
a one-time S256 PKCE code, sees just the public fields of her tenant's invoice,
gets a concealed `404` for the other tenant's invoice, and gets a `403` when she
tries to write. More list requests trigger a per-subject `429`. The script
rotates and revokes the refresh token and checks that the revoked access token
returns `401`.

Use a fresh server instance for each run. For tests, `app.state.security.audit_events`
gives access to redacted security decisions and their request IDs.
