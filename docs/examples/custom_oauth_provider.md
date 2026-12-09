# Custom OAuth provider

This fictional Bookshelf provider uses public Semblance APIs to configure its
own paths, discovery metadata, browser consent page, client registrations, and
error JSON format. Run it from the repository root:

```bash
pip install -e .
python -m uvicorn examples.custom_oauth_provider.app:app --host 127.0.0.1 --port 8000
```

The browser client is registered at `http://localhost:8000/callback`. Generate
a PKCE verifier and open the printed authorization URL in a browser:

```bash
python - <<'PY'
from base64 import urlsafe_b64encode
from hashlib import sha256
from secrets import token_urlsafe
from urllib.parse import urlencode

verifier = token_urlsafe(32)
challenge = urlsafe_b64encode(sha256(verifier.encode()).digest()).rstrip(b"=").decode()
state = token_urlsafe(16)
parameters = {
    "response_type": "code",
    "client_id": "bookshelf-browser",
    "redirect_uri": "http://localhost:8000/callback",
    "scope": "books:read offline_access",
    "state": state,
    "code_challenge": challenge,
    "code_challenge_method": "S256",
}
print("Verifier (keep it for the token request):", verifier)
print("Expected state (compare with the callback):", state)
print("Open: http://localhost:8000/identity/authorize?" + urlencode(parameters))
PY
```

Allow access on the consent page. Before exchanging the code, compare the
callback's state with the expected state printed by the script. Continue only
when they match. Exchange the code using the verifier printed above:

```bash
curl --data-urlencode 'grant_type=authorization_code' \
  --data-urlencode 'client_id=bookshelf-browser' \
  --data-urlencode 'code=<code-from-callback>' \
  --data-urlencode 'code_verifier=<printed-verifier>' \
  --data-urlencode 'redirect_uri=http://localhost:8000/callback' \
  http://localhost:8000/identity/token
```

Use the returned access token with `GET /books`. The service client also
supports the client-credentials grant:

```bash
curl -u bookshelf-service:example-secret \
  -d grant_type=client_credentials http://localhost:8000/identity/token
```

The browser grant can also refresh and revoke its tokens:

```bash
curl --data-urlencode 'grant_type=refresh_token' \
  --data-urlencode 'client_id=bookshelf-browser' \
  --data-urlencode 'refresh_token=<refresh-token>' \
  http://localhost:8000/identity/token

curl --data-urlencode 'client_id=bookshelf-browser' \
  --data-urlencode 'token=<access-token-or-refresh-token>' \
  http://localhost:8000/identity/revoke
```

Invalid service credentials return the example's `code` and `message` error
fields. The discovery document is available at
`/.well-known/bookshelf-authorization-server`.

## Provider implementation

```python
{% include-markdown "../../examples/custom_oauth_provider/app.py" %}
```
