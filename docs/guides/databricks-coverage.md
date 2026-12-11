# Databricks operation coverage

These levels describe the simulated HTTP contract. **Exact** covers the tested
route and applicable response shape. **Representative** provides fixture-based
behavior with limitations. A **stub** recognizes an operation with limited
behavior. **Unsupported** entries have no working simulation. Check operation
notes and the [Databricks guide](databricks.md) for auth and behavior details.

<!-- adapter-operations -->

The [shipped manifest](https://github.com/eddiethedean/semblance/blob/main/packages/semblance-databricks/src/semblance_databricks/compatibility.yaml)
includes the contract tests behind individual entries.
