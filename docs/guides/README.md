# Guides

Start with [Getting started](getting-started.md), then choose the behavior your simulator needs. Each guide explains the relevant models and options; the [examples](../examples/README.md) provide complete apps with requests and responses.

## Guides

| Guide | Description |
|-------|-------------|
| [Getting Started](getting-started.md) | Install, first API, and run |
| [Route signatures](route-signatures.md) | Type path, query, and body inputs, declare responses, and reuse guards |
| [Concepts](concepts.md) | Requests, responses, generation, seeding, and state |
| [Realistic data with Capper](realistic-data.md) | Generate names, emails, companies, and cities |
| [Input and Output Binding](input-output-binding.md) | FromInput, DateRangeFrom, query/body/path |
| [Advanced Links](advanced-links.md) | WhenInput, ComputedFrom, nested models |
| [Pagination](pagination.md) | PageParams, PaginatedResponse |
| [Simulation Options](simulation-options.md) | Error rate, latency, rate limiting, filter_by, response validation |
| [OAuth simulation](oauth.md) | Issue local access tokens and protect selected routes |
| [API security profiles](security.md) | Exercise fixture login, credential combinations, resource rules, and response projections |
| [Stateful Mode](stateful-mode.md) | Create, read, replace, update, and delete stored resources |
| [CLI and configuration](cli.md) | Scaffold, validate, serve, export, and configure defaults |
| [Plugins](plugins.md) | Custom link types, register_link |
| [Testing](testing.md) | test_client, deterministic seeding, property-based testing, pytest |
| [Request links](request-links.md) | Copy headers and cookies into responses |
| [Cookbook](cookbook.md) | Short recipes for common tasks |
| [Foundry adapter](foundry.md) | unofficial ontology-read mock (`semblance-foundry`) |
| [Databricks adapter](databricks.md) | unofficial workspace REST mock (`semblance-databricks`) |
| [Troubleshooting](troubleshooting.md) | common 404/422/429, stateful, and link issues |

## Looking up an option?

Use the [API reference](../api/index.md) for constructor options, route defaults, field links, and testing helper signatures. Use the [CLI reference](cli.md) for command syntax and configuration loading.
