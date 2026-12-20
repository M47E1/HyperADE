# HyperADE v1 compatibility

Product releases, wire versions and SQLite migration numbers advance independently.
A v1 upgrade must still accept existing v1 inputs and produce outputs that existing
v1 readers can consume.

## Frozen interfaces

- **[Protocol schemas](../packages/protocol/schemas/)** (`*.json`): keep field names,
  types, requiredness, limits, enum values and meanings. Add optional fields only
  where older readers accept them. An object with `additionalProperties: false`
  is closed: even a new optional field can break the old reader. In particular,
  keep both messages of `POST {PREFIX}/handshake` unchanged (`PREFIX = /node/v1`).
  A different handshake needs a separate endpoint such as
  `POST {PREFIX}/handshake/v2`, not a new field on v1.
- **[Hub HTTP and SSE](architecture.md#route-reference)**: preserve methods, routes,
  authentication, status codes and request/response semantics. Keep the
  [event envelope](../packages/protocol/schemas/events.schema.json), thread ID rules
  and replay by `GET /api/events?since=N` (including `409` for an expired cursor).
  Extend only open payloads; for example, `turn.block` is closed. Keep the legacy
  Node event set for clients that do not negotiate the extended stream.
- **[MCP](../packages/mcp-server/README.md)**: preserve tool names, input schemas,
  results and authorization. The defaults are `hyperade_list_nodes`,
  `hyperade_list_tasks`, `hyperade_create_handoff`, `hyperade_apply_handoff`,
  `hyperade_request_approval` and `hyperade_drop_send`. `hyperade_spawn_worker`
  requires `--allow-spawn`. The five optional seat-bound tools are **stdio only**:
  `hyperade_room_peers`, `hyperade_room_send`, `hyperade_room_wait`,
  `hyperade_room_read` and `hyperade_room_work`. All five return JSON objects as
  required by MCP `structuredContent`: `hyperade_room_peers` returns
  `{"peers": [...]}` rather than a bare array. No timeout or disconnect grants approval.
- **[Extension API v1](extension-agent-guide.md)**: existing `extension.json`
  manifests (`schema: 1`) must load without rewrites. Keep `id`, `name`, `version`,
  `target`, UI slots and configuration semantics. Preserve `register_hub(ctx)`
  and the public `HubExtensionContext` contract: `ext_id`, `ext_dir`, `data_dir`,
  `route`, `get_config`, `request_node_ext` and `on_close`. Capability-gated methods
  (`usage_turns`, `status_counts`, `list_inbox`, `resolve_decision`) still require
  their grants. Private attributes are not an extension API.
- **[SQLite](../packages/state-store/hyperade_state_store/db.py)**: migrations are
  append-only from v1 (current baseline: v15). Never edit, reorder or remove a
  published `_MIGRATIONS` tuple. Append a new migration, including for corrections.
  Upgrade in order; reject databases newer than the running Hub. No downgrade is implied.

## Runtime and distribution

The core keeps `dependencies = []`. Lite runs on Python 3.10+ with `python -S`
by default. The Windows [Lite ZIP](packaging.md) excludes system runtimes and
must be **< 3.00 MiB** (3,145,728 bytes) in v1.0.1+, up from **< 2.5 MiB** in v1.0.0.
The offline Python portable ZIP has a separate **< 2.5 MiB** budget
(2,621,440 bytes), checked by `scripts/bench_baseline.py`.

[`hyperade[crypto]`](packaging.md#optional-crypto) (`cryptography>=42,<45`) is optional. For a
mixed deployment, upgrade Nodes first, then the Hub, before enabling enhanced features.
Stop the services and back up the complete data directories before upgrading.
Never downgrade in place against a shared or migrated directory. Restore the
matching backup separately for rollback. See [installation and CLI name conflicts](packaging.md#install-or-upgrade).

Drop's **64 KiB** is the engine's read/write buffer, not a chunk size or an
end-to-end memory bound. Handoff `patch_sha256` checks patch integrity; it is not
an independent digital signature. The [source is MIT-licensed](../LICENSE).
`-commercial` builds exclude non-commercial sprites and retain
[third-party notices](../THIRD_PARTY_NOTICES.md).

## Changes and checks

Announce deprecations in the release notes with a replacement and migration steps.
Keep the old contract working throughout v1. Ship breaking changes under a distinct
version; remove deprecated interfaces only in a new major release.

From the repository root (POSIX shell; the suite runner normally sets `PYTHONPATH`):

```sh
python -B -S -X utf8 packages/protocol/tests/test_v1_compat.py
PYTHONPATH=packages/protocol python -B -S -X utf8 scripts/run_all_tests.py --suite protocol
python -B -S -X utf8 scripts/bench_baseline.py --check
```

The benchmark uses a fresh store and demo Gateway, then indexes 1,000 tasks and
10,000 bilingual messages in a separate store. It runs ten rounds of English,
Chinese and mixed queries. Timings are observations. Entry JS and CSS
(gzip level 6, static imports only) have a warning-only 61,440-byte budget.

`scripts/bench_baseline.py --check` enforces three requirements: correct row
counts, nonzero total hits and `lite_zip_bytes` **< 2.5 MiB** (2,621,440 bytes).
`lite_zip_bytes` measures the offline Python portable ZIP (`HyperADE-portable.zip`).
The Windows Lite ZIP has a separate **< 3.00 MiB** release gate in v1.0.1+.

Use `--web-dist DIR` to supply a built UI; otherwise the script packages
`packages/web-ui/dist` if it contains `index.html`, or `demo-web` if not.
With no UI build, the entry size is `null` (`skipped_no_dist`), not zero.
Check `web_dist_mode` before comparing sizes. `--out FILE` saves the same JSON
that is printed to stdout.
