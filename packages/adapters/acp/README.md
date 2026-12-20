# ACP v1 adapters

Python 3.10+; no pip dependencies. Add this directory and the repository's `adapters/base`, `protocol`, `drop-v2`, and `ops-dx` package roots to `PYTHONPATH`.

`AcpAdapter` runs a resident ACP CLI over stdio. Built-in presets:

- Protocol-tested and contract-verified: `opencode acp`, `gemini --acp`.
- Experimental (not live-tested): `kimi acp`, `qwen --acp`, `goose acp`, `auggie --acp`, `cline --acp`, `copilot --acp --stdio`.

The node attaches detected CLIs; Windows discovery skips the VS Code Copilot shim. `HYPERADE_ENABLE_ADAPTERS` can explicitly list [adapter IDs](../../../docs/adapter-guide.md) even when offline. For example, `HYPERADE_ACP_CUSTOM` can contain `[{"id":"extra","display_name":"Extra","command":"extra","args":["--acp"]}]`.

Built-in IDs are reserved. Before upgrading, rename any custom ACP entries using `goose`, `auggie`, `cline`, or `copilot`.

Permissions are surfaced as approval events. An ordinary accept selects a one-time grant if offered; a remembered grant requires selecting its exact option ID. Steer cancels and restarts in the same session. The adapter does not replay a prompt after disconnect.
