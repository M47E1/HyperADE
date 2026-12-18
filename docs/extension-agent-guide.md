# HyperADE Extension Agent Guide (v1.2)

Zero-dep (Python 3.10+ stdlib, `python -S`), zero-build (ES module + CSS). Dir name must match `id`.

## `extension.json` (`schema: 1`)

```json
{
  "schema": 1, "id": "my-ext", "name": "My Ext", "version": "0.1.0", "target": "hub",
  "backend": "backend.py",
  "ui": {"entry": "ui/index.js", "style": "ui/style.css",
    "slots": [{"kind": "nav_tab", "label": "My Ext", "badge_endpoint": "badge"}]},
  "config_schema": [{"key": "url", "label": "URL", "type": "url"},
    {"key": "key", "label": "Key", "type": "secret"}],
  "context_provider": {"id": "ctx", "label": "Docs", "trigger": "@docs",
    "description": "Search docs.", "endpoint": "context"}
}
```

- Req: `schema` (`1`), `id` (`^[a-z0-9][a-z0-9_-]{0,31}$`), `name` (`<=80`), `version` (`<=32`), `target` (`hub|node|both`).
- Opt: `description` (`<=500`), `author` (`<=80`), `permissions_note` (`<=300`), `backend` (`*.py`), `ui`, `config_schema`, `context_provider`.
- UI files under `ui/` (`<=4 MiB`, `/api/ext-assets/{id}/ui/...`): `entry` (`.js|.mjs`), `style?` (`.css`), `slots` (`1..16`). No unknown/duplicate keys, `..`, `%`, `\`, or dotfiles.

## UI Slots (`UI_SLOT_KINDS`)

`nav_tab`, `topology_node_card`, `topology_header_widget`, `patch_bay_item`, `commander_hero_widget`, `fleet_compute_card`.

Opt: `id`, `label` (`<=40`), `short_label` (`<=16`), `icon` (`<=32`), `position` (`before_agents|after_agents`), `node_scope` (`local|remote|all`), `node_kind` (`host|ephemeral|endpoint|all`), `adapter_scope` (`1..16`), `order`, `badge_endpoint` (`GET` -> `{"count":n}` or `{"unread":n}`).

## `config_schema` & `context_provider`

- **`config_schema`** (max 32): req `key` (`^[a-z][a-z0-9_]{0,31}$`), `label` (`<=80`), `type`; opt `required`, `default`, `options` (`select`, `1..64`), `description` (`<=240`). Types: `url|string|number|boolean|select|secret` (`secret` forbids `default`). `GET/POST /api/extensions/{id}/config` masks secrets as `{"configured": bool}` (`""` keeps, `null` clears).
- **`context_provider`**: req `id`, `label` (`<=60`), `trigger` (`^@[a-z0-9_-]{1,31}$`), `description` (`<=240`), `endpoint`. `POST /api/ext/{id}/context` (or `/{endpoint}`): req `<=16 KiB` JSON `{"query","workspace_id"?,"max_items"?:1..100}`; resp 2xx `{"items":[{"title","source","snippet"}]}` with decoded UTF-8 text `<=32 KiB` pre/post-redaction (else `502`).

## Backend & Frontend

- `register_hub(ctx)` (opt `register_node(ctx)`): `ctx.ext_id`, `ctx.ext_dir`, `ctx.data_dir`; `ctx.route("GET"|"POST", subpath, fn)` (`/*` suffix ok; returns JSON, `(status, body)`, or `(status, headers, bytes)`); `ctx.get_config()`; `ctx.request_node_ext(...)`; cleanup via `ctx.on_close(fn)` (module-level `close()` is not called). Node adds `node_id`, `register_telemetry(fn, interval=5.0)` (`<=16 KiB`).
- `mount(slot, container, api)` returning opt `() => void` cleanup (fetches abort on unmount; off in demo mode). Avoid `innerHTML`.
- `api`: `extId`, `nodeId?`, `adapterId?`, `nodeKind?`, `online?`, `compute?`, `node?`, `mesh`, `theme`; `fetchExt(path, init?)`, `fetchNodeExt(nodeId, path, init?)`, `setLinks(links)` (max 12), `notifyBadges()`, `notifyLayout()`.

## CSS & Security

Tokens: `--bg`, `--panel`, `--card`, `--ink`, `--muted`, `--accent`, `--second`, `--mint-ink`, `--bad`, `--hair`, `--mono` (plus `--warn`, `--ui`, `--chamfer-4/6/8/12`).

- **No Left Accent Border**: ban left/inline-start borders, stripe overlays, or left inset shadows; use tonal fills, spacing, chamfers, or badges.
- Static scan: stdlib-only; no `shell=True`, `eval`, `exec`, `LD_PRELOAD`, or `PATH` shims; no dotfiles, agent state/auth files (`~/.claude*`, `~/.codex*`, `state_*.sqlite*`), `.env*`, `.ssh`, or `.git/hooks`; no symlinks, hardlinks, `__pycache__`, `.pyc`, or case-colliding names.
- Explicit owner trust: managed/GUI modules start disabled until SHA-256 confirmation; edits revoke the pin.
- CLI: `hyperade ext init <id> --template <rag|feed|compute|api>`, `hyperade ext check <path>`.
