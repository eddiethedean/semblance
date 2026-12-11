# Databricks fixture schema v1

Use a UTF-8 YAML (`.yaml` or `.yml`) or JSON mapping. Use the field names as
listed, including `workspaceId`, `secretScopes`, and `workspaceObjects`.
Structured entries reject extra keys. Run
`semblance-databricks validate databricks.yaml` to check the schema and
cross-references. See [the walkthrough](../guides/fixtures.md#databricks-workspace-fixture)
for a complete file and HTTP request.

## Document

<!-- fixture-model: FixtureDocument -->

| Field | Type | Default | Meaning |
| --- | --- | --- | --- |
| `version` | integer | Required | Use `1`. |
| `workspace` | workspace | `{}` | Optional workspace metadata. Its fields default as shown below. |
| `clusters` | list of clusters | `[]` | Clusters present on startup. |
| `jobs` | list of jobs | `[]` | Jobs present on startup. |
| `runs` | list of runs | `[]` | Existing job runs and their results. |
| `warehouses` | list of warehouses | `[]` | SQL warehouse records. |
| `secretScopes` | list of secret scopes | `[]` | Scope and key names for metadata responses. |
| `dbfs` | list of DBFS entries | `[]` | In-memory files and directories. |
| `workspaceObjects` | list of workspace objects | `[]` | Workspace tree entries. |

## Workspace

<!-- fixture-model: FixtureWorkspace -->

| Field | Type | Default | Meaning |
| --- | --- | --- | --- |
| `workspaceId` | string | `"1234567890"` | Workspace identifier accepted as fixture metadata. The adapter uses `DatabricksMockConfig.org_id` for its HTTP org identifier. |
| `name` | string | `"acme"` | Fixture workspace label. The fixture loader does not apply this label to runtime state. |

## Cluster

<!-- fixture-model: FixtureCluster -->

| Field | Type | Default | Meaning |
| --- | --- | --- | --- |
| `cluster_id` | string or null | `null` | Unique cluster identifier. Omit it to generate an ID. |
| `cluster_name` | string | Required | Cluster display name. |
| `spark_version` | string | `"13.3.x-scala2.12"` | Runtime version exposed in the cluster response. |
| `node_type_id` | string | `"i3.xlarge"` | Node type label. |
| `state` | string | `"RUNNING"` | Initial cluster state. Use `"PENDING"` for a startup transition. |
| `num_workers` | integer | `1` | Worker count reported by the mock. |
| `startup_delay_ticks` | integer | `0` | Remaining ticks before startup completes. |
| `startup_failure` | boolean | `false` | Send a pending cluster to an error state on completion. |

## Job

<!-- fixture-model: FixtureJob -->

| Field | Type | Default | Meaning |
| --- | --- | --- | --- |
| `job_id` | string or null | `null` | Unique job identifier. When unset, the loader uses `1001` plus the number of jobs already loaded. |
| `name` | string | Required | Name in the job settings. |
| `creator_user_name` | string | `"user@acme.example"` | Creator name. Fixture load adds a `CAN_MANAGE` ACL entry for this user. |
| `in_workspace_folder` | boolean | `false` | Whether the job is marked as being in a workspace folder. Use a literal boolean. |

## Run

<!-- fixture-model: FixtureRun -->

| Field | Type | Default | Meaning |
| --- | --- | --- | --- |
| `run_id` | string or null | `null` | Unique run identifier. When unset, the loader uses `2001` plus the number of runs already loaded. |
| `job_id` | string or null | `null` | Existing fixture job to associate with the run. A nonempty ID must refer to a defined job. |
| `run_name` | string | `"nightly"` | Run display name. |
| `life_cycle_state` | string | `"TERMINATED"` | Initial lifecycle state. |
| `result_state` | string or null | `"SUCCESS"` | Result state returned in run metadata. |
| `output_notebook` | string or null | `null` | Notebook result in run output. Null and empty strings fall back to `"ok"`. |

## Warehouse

<!-- fixture-model: FixtureWarehouse -->

| Field | Type | Default | Meaning |
| --- | --- | --- | --- |
| `id` | string or null | `null` | Unique warehouse identifier. Defaults to `wh-1` for the first warehouse and increments by position. |
| `name` | string | Required | Warehouse display name. |
| `state` | string | `"RUNNING"` | Initial SQL warehouse state. |

## Secret scope

<!-- fixture-model: FixtureSecretScope -->

| Field | Type | Default | Meaning |
| --- | --- | --- | --- |
| `name` | string | Required | Unique scope name. |
| `keys` | list of strings | `[]` | Names of keys in the scope. The adapter stores a redacted placeholder for each. |

## DBFS entry

<!-- fixture-model: FixtureDbfs -->

| Field | Type | Default | Meaning |
| --- | --- | --- | --- |
| `path` | string | Required | DBFS entry path. Use an absolute path such as `/docs/readme.txt`. |
| `is_dir` | boolean | `false` | Whether the entry is a directory. |
| `content` | string | `""` | File text encoded as UTF-8 for reads. |

## Workspace object

<!-- fixture-model: FixtureWorkspaceObject -->

| Field | Type | Default | Meaning |
| --- | --- | --- | --- |
| `path` | string | Required | Workspace object path. |
| `object_type` | string | `"NOTEBOOK"` | Object type reported by the workspace API. Use `"DIRECTORY"` for folders. |

The loader rejects duplicate cluster, job, run, warehouse, and secret scope
IDs or names as appropriate. In DBFS and workspace object lists, a later entry
with the same path replaces the earlier one.
