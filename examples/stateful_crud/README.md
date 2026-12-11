# Stateful CRUD example

Create two users with distinct input IDs. Update one user and verify the other
survives unchanged. See the [Python source](https://github.com/eddiethedean/semblance/blob/main/examples/stateful_crud/app.py).

From the repository root, start a fresh server:

```bash
semblance run examples.stateful_crud.app:api --port 8000
```

In a second terminal, create Alice and Bob:

```bash
curl -fsS -X POST http://127.0.0.1:8000/users \
  -H 'Content-Type: application/json' -d '{"id":"user-1","name":"alice"}'
curl -fsS -X POST http://127.0.0.1:8000/users \
  -H 'Content-Type: application/json' -d '{"id":"user-2","name":"bob"}'
```

Each request returns 200 and echoes its own ID and name. Replace Alice's
record with PUT, then update the same ID with PATCH:

```bash
curl -fsS -X PUT http://127.0.0.1:8000/users/user-1 \
  -H 'Content-Type: application/json' -d '{"name":"alice-replaced"}'
curl -fsS -X PATCH http://127.0.0.1:8000/users/user-1 \
  -H 'Content-Type: application/json' -d '{"name":"alice-updated"}'
curl -fsS http://127.0.0.1:8000/users
```

The list returns both records:

```json
[{"id":"user-1","name":"alice-updated"},{"id":"user-2","name":"bob"}]
```

Delete Alice and then look up her ID:

```bash
curl -i -X DELETE http://127.0.0.1:8000/users/user-1
curl -i http://127.0.0.1:8000/users/user-1
```

DELETE returns 204 with an empty body. The lookup returns 404 with
`{"detail":"Not found"}`. See [stateful mode](../../docs/guides/stateful-mode.md)
for how PATCH handles omitted fields and how state is isolated.
