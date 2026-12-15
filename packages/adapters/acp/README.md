# ACP v1 adapters

Python 3.10+; no pip dependencies. Add this directory and the repository's `adapters/base`, `protocol`, and `drop-v2` package roots to `PYTHONPATH`.

`AcpAdapter` runs a resident ACP CLI over stdio. Built-in presets: `opencode acp`, `gemini --acp`, `kimi acp` (experimental), `qwen --acp` (experimental). The node attaches detected CLIs; `HYPERADE_ENABLE_ADAPTERS` can explicitly list IDs even when offline. For example, `HYPERADE_ACP_CUSTOM` can contain `[{"id":"extra","display_name":"Extra","command":"extra","args":["--acp"]}]`.

Permissions are surfaced as approval events. An ordinary accept selects a one-time grant if offered; a remembered grant requires selecting its exact option ID. Steer cancels and restarts in the same session. The adapter does not replay a prompt after disconnect.
