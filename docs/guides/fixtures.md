# Author fixtures

A fixture provides known data for client tests. Use the adapter's
`fixture init` command to copy its full bundled example. Both adapters
accept YAML or JSON with `version: 1` and reject unknown fields on their
structured models.

## Foundry ontology fixture

Save this as `foundry.yaml`:

```yaml
version: 1
ontologies:
  - apiName: acme
    objectTypes:
      - apiName: Employee
        primaryKey: employeeId
        properties:
          employeeId:
            dataType: {type: string}
          name:
            dataType: {type: string}
        objects:
          - employeeId: "1"
            name: Ada Lovelace
```

The ontology and object type `apiName` values appear in URLs. Each object
needs a unique value for its type's `primaryKey`. To add relationships,
start from the bundled `linkTypes` definitions and reference existing
source and target objects. The full fixture also shows `actionTypes`
metadata and `queryTypes` with static results.

```bash
semblance-foundry validate foundry.yaml
semblance-foundry serve --fixture foundry.yaml
```

Request `GET http://127.0.0.1:8765/api/v2/ontologies/acme/objects/Employee`.
Expect 200 and one object with `employeeId` of `"1"` and `name` of
`"Ada Lovelace"`. Removing `primaryKey` makes validation fail.
[Foundry fixture models](https://github.com/eddiethedean/semblance/blob/main/packages/semblance-foundry/src/semblance_foundry/fixtures/loaders.py)

## Databricks workspace fixture

Save this as `databricks.yaml`:

```yaml
version: 1
workspace:
  workspaceId: "1234567890"
  name: acme
clusters:
  - cluster_id: "cluster-1"
    cluster_name: ingest
    state: RUNNING
```

Set explicit IDs when the test needs stable references. The bundled fixture
shows how to associate a run's `job_id` with a job, and where to define
warehouses, secret metadata, and DBFS entries.

```bash
semblance-databricks validate databricks.yaml
semblance-databricks serve --fixture databricks.yaml
```

Request `GET http://127.0.0.1:8766/api/2.1/clusters/list`. Expect 200 and
a `clusters` array containing `cluster_id: cluster-1`. Removing the
cluster's `cluster_name` makes validation fail.
[Databricks fixture models](https://github.com/eddiethedean/semblance/blob/main/packages/semblance-databricks/src/semblance_databricks/fixtures/loaders.py)

## Core JSON fixture links

Core `FromJsonFixture` and `FromNestedFixture` resolve relative paths
from the server process's current working directory. Use an absolute path
built from your app module's `__file__` if the launch directory varies.
The process caches parsed files by resolved path. Restart after editing a
fixture to ensure the next request reads the new content. See
[selectors and strict misses](advanced-links.md#json-fixture-links).
