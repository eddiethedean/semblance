# Foundry fixture schema v1

Use a UTF-8 YAML (`.yaml` or `.yml`) or JSON mapping. The tables use serialized
field names. The loader also accepts Python field names such as `api_name`
for aliased fields. Structured entries reject extra keys. Object rows and
metadata maps can contain arbitrary keys and JSON-compatible values.

Run `semblance-foundry validate foundry.yaml` to check the schema and
cross-references. See [the walkthrough](../guides/fixtures.md#foundry-ontology-fixture)
for a complete file and HTTP request.

## Document

<!-- fixture-model: FixtureDocument -->

| Field | Type | Default | Meaning |
| --- | --- | --- | --- |
| `version` | integer | Required | Use `1`. |
| `ontologies` | list of ontologies | `[]` | Ontologies served by this mock. |

## Ontology

<!-- fixture-model: FixtureOntology -->

| Field | Type | Default | Meaning |
| --- | --- | --- | --- |
| `apiName` | string | Required | Unique ontology name used in paths. |
| `displayName` | string or null | `null` | Display label. Omit it to use the API name. |
| `description` | string or null | `null` | Ontology description. |
| `rid` | string or null | `null` | Resource identifier. The adapter generates one from the ontology name and seed when unset. |
| `objectTypes` | list of object types | `[]` | Object types and their rows. |
| `linkTypes` | list of link types | `[]` | Directed relationships between types in this ontology. |
| `actionTypes` | list of action types | `[]` | Action metadata. |
| `queryTypes` | list of query types | `[]` | Query metadata and optional results. |

## Object type

<!-- fixture-model: FixtureObjectType -->

| Field | Type | Default | Meaning |
| --- | --- | --- | --- |
| `apiName` | string | Required | Object type name, unique within the ontology. |
| `primaryKey` | string | Required | Row key used for object lookups. Every row needs a value. The loader converts that value to a string for identity and rejects empty or duplicate keys. |
| `displayName` | string or null | `null` | Display label. Omit it to use the API name. |
| `description` | string or null | `null` | Object type description. |
| `status` | string | `"ACTIVE"` | Status returned in object type metadata. |
| `properties` | map of property names to property metadata | `{}` | With an empty map, the loader infers string property metadata from the first row. It supplies metadata for the primary key when absent. |
| `objects` | list of maps | `[]` | Object rows keyed by property name. Values remain fixture data. |

## Property

<!-- fixture-model: FixtureProperty -->

| Field | Type | Default | Meaning |
| --- | --- | --- | --- |
| `dataType` | map | `{"type":"string"}` | Data type metadata returned to clients. It describes the property without coercing fixture row values. |
| `displayName` | string or null | `null` | Display label. Omit it to use the property name. |
| `description` | string or null | `null` | Property description. |

## Link type

<!-- fixture-model: FixtureLinkType -->

| Field | Type | Default | Meaning |
| --- | --- | --- | --- |
| `apiName` | string | Required | Link type name, unique within the ontology. |
| `from` | string | Required | API name of the source object type. |
| `to` | string | Required | API name of the target object type. |
| `objects` | list of link pairs | `[]` | Rows that participate in this relationship. |

### Link pair

<!-- fixture-model: FixtureLinkPair -->

| Field | Type | Default | Meaning |
| --- | --- | --- | --- |
| `from` | string | Required | Existing primary key on the source object type. |
| `to` | string | Required | Existing primary key on the target object type. |

Unknown types and missing keys cause fixture loading to fail. Quote
numeric-looking keys in YAML so they remain strings.

## Action type

<!-- fixture-model: FixtureActionType -->

| Field | Type | Default | Meaning |
| --- | --- | --- | --- |
| `apiName` | string | Required | Unique action type name within the ontology. |
| `displayName` | string or null | `null` | Display label. Omit it to use the API name. |
| `description` | string or null | `null` | Action description. |
| `parameters` | map | `{}` | Parameter metadata for the action type endpoint. |

Applying an action is unsupported. For a known ontology, `apply` and
`applyBatch` return HTTP 501 `UnsupportedOperation` with valid credentials
in strict auth mode. In optional or disabled auth mode they return HTTP 404
`NotFound`.

## Query type

<!-- fixture-model: FixtureQueryType -->

| Field | Type | Default | Meaning |
| --- | --- | --- | --- |
| `apiName` | string | Required | Unique query type name within the ontology. |
| `displayName` | string or null | `null` | Display label. Omit it to use the API name. |
| `description` | string or null | `null` | Query description. |
| `result` | query result or null | `null` | Optional static result. Use [a registered callback](../guides/foundry.md#query-callbacks) for dynamic results. |

### Query result

<!-- fixture-model: FixtureQueryResult -->

| Field | Type | Default | Meaning |
| --- | --- | --- | --- |
| `type` | string | `"static"` | Only `"static"` is accepted. |
| `value` | any JSON value | `null` | Returned as the static result when present and non-null. |
| `objects` | list of maps or null | `null` | With a null or absent `value`, the adapter wraps these rows in `{"data":[...]}`. Omit both fields to return `{"data":[]}`. |
