# HyperADE architecture and security model

HyperADE separates the browser-facing gateway from the process that runs an agent. The same node contract serves a local workstation or a remote peer. **The trust boundary is the operator and their machines, not an untrusted tenant.** Pairing grants access to agent sessions and actions; it does not sandbox agent execution or override the CLI's permission policy.

```mermaid
flowchart LR
    Browser["Desktop browser / mobile PWA"]
    Shell["Windows WebView2 shell"]
    Access["Cloudflare Access proxy (optional)"]
    subgraph A["Machine A"]
        HubA["hub-gateway"]
        NodeA["node-agent / embedded NodeApp"]
        AgentA["Local CLI adapters"]
        HubA -->|"In-process if embedded"| NodeA
        NodeA --> AgentA
    end
    subgraph B["Machine B"]
        HubB["hub-gateway (optional)"]
        NodeB["node-agent / NodeApp"]
        AgentB["Local CLI adapters"]
        HubB -->|"Own local node"| NodeB
        NodeB --> AgentB
    end
    Browser -->|"Same-origin API and SSE"| HubA
    Browser -.-> Access
    Access -.->|"RS256 JWT"| HubA
    Shell -->|"Loopback Nonce/Proof"| HubA
    HubA -->|"Paired requests over Tailscale"| NodeB
```

## Roles and wire boundaries

- **Source launcher:** `python3 scripts/hyperade.py hub|node|demo|up|doctor|ext|mcp|crypto|desktop` dispatches to the CLIs without a dependency install or manual `PYTHONPATH`; use `python` where that is the Windows executable name. The core keeps `dependencies = []`; Lite can run with `python -S`.
- **[Optional crypto](../THIRD_PARTY_NOTICES.md#optional-python-dependency-cryptography):** `hyperade crypto status` checks the same private virtual environment used at launch. Only an explicit `hyperade crypto enable` installs `cryptography>=42,<45` there for Web Push or Mesh AEAD v2.
- [**`node-agent`**](../packages/node-agent/README.md) owns adapter calls, node-wide events, incoming Drop files, and artifact grants. Run it as an HTTP service (default `127.0.0.1:18090`) or embed `NodeApp` with no listener. Its CLI runs a node, not a browser-facing Hub.
- [**`hub-gateway`**](../packages/hub-gateway/README.md) serves the UI and API on one origin (default `127.0.0.1:18089`). It can embed the local `NodeApp`, fall back to a lightweight host, and proxy authenticated requests to other machines' Node Agents. The roles are symmetric across machines: either can run its own Hub and serve its own Node Agent. There is no automatic Hub election, Hub-to-Hub replication, or reverse grant from a one-way pairing.
- **Events:** The Node Agent streams `GET /node/v1/events?since=N`. The Hub collects local and remote events and gives them a single sequence for `GET /api/events?since=N`. The local [state store](../packages/state-store/README.md) retains replay across Hub restarts (50,000 events or seven days, whichever comes first). On foreground or network recovery the UI reconnects immediately, refreshes the mesh and known active threads, and replays retained events when possible. An out-of-window cursor gets `409`; recovery then reconnects without that cursor. LIVE DEMO uses simulated nodes and resets the Hub event stream on mode switches.
- **Write leases:** The Node Agent serializes writes to a thread, rejecting concurrent writes with `409 thread_busy` and outdated `expected_turn_seq` with `409 stale_turn_seq`. Starts return `turn_seq`; the UI rereads detail after steer/stop and on a conflict. This is per thread and process, not a distributed lock. An interrupted write is not silently replayed by the UI.
- **Adapter transports:** A universal ACP stdio engine drives AGY ACP, the bundled ACP presets, and custom `HYPERADE_ACP_CUSTOM` entries. Pi uses native RPC and DSH uses the headless CLI with JSON output. See the [adapter guide](adapter-guide.md) for preset IDs and verification tiers. ACP and Pi expose live approvals in thread detail so the UI can restore prompts after a disconnect.

## Route reference

[v1.4.0](../CHANGELOG.md#140--2026-12-22) upgrades SQLite schema from v17 to v18 (`automation_runs.digest_json`). Product milestones, SQLite schema versions and the Node protocol version are independent. The [v0.6.1 smoke checklist](smoke-checklist.md) covers only part of the surface below.

| Surface | Routes and scope |
| --- | --- |
| Hub bootstrap | `GET /api/health`, `POST /api/browser/ticket` |
| Task projection | `GET /api/tasks` with optional `node_id`, `adapter_id` and `state` filters. Missing values are reported as `N/A`. |
| Task digest | `GET /api/tasks/digest` reads only the Hub database. Up to ten tasks per section, newest updates first. Pending decisions and approval waits take precedence; running tasks without activity for over 120 seconds are stuck. The last hour of completions and aborts appears under progress and stuck respectively. Demo returns empty sections. |
| Task outputs | Loopback owner only, no tunnel, mobile or demo. `POST /api/tasks/{id}/made` accepts `{"paths":["reports/result.txt"]}` relative to the task's registered local workspace. Up to 12 distinct paths, 2 MiB each; re-registering a path refreshes its fingerprint, not its ID. `GET` lists metadata; `GET /api/tasks/{id}/made/{artifact_id}/download` rechecks the live registration, file safety, size and SHA-256 before returning an attachment. |
| Decision inbox | `GET /api/inbox` (`status`, `limit`) and `POST /api/inbox/{id}/resolve` (owner auth, non-demo, `<= 16 KiB` JSON body). Unified two-phase settlement with `/approve`; sensitive prompts are filtered before persistence/SSE/notify and blocked from accept/answer (`403 filtered_decision_blocked`). |
| Rooms | `GET /api/rooms` (`status`, `limit`), `POST /api/rooms`, `GET /api/rooms/{id}`, `POST /api/rooms/{id}/pause`, `POST /api/rooms/{id}/resume`, `POST /api/rooms/{id}/archive`, `DELETE /api/rooms/{id}`. Room routes exclude mobile and demo; tunnels allow reads only. |
| Room history | `GET /api/rooms/{id}/chronicle` pages through recorded room events (up to 200 per page). Paused rooms remain visible in the room list. |
| Room seats | `POST /api/rooms/{id}/seats`, `POST /api/rooms/{id}/seats/{seat_id}`, `DELETE /api/rooms/{id}/seats/{seat_id}`. |
| Room tasks and messages | `GET /api/rooms/{id}/tasks`, `POST /api/rooms/{id}/tasks`, `GET /api/rooms/{id}/messages` (`before_id`, `limit`), `POST /api/rooms/{id}/message`. |
| Automation management | `GET /api/automations`, `POST /api/automations`, `POST /api/automations/{id}`, `DELETE /api/automations/{id}`, `POST /api/automations/{id}/run` (manual test run), `GET /api/automations/{id}/runs` (`limit`, `offset`), `GET /api/automations/brief` (`hours`, 24h sanitized digest for Morning Brief). Primary loopback owner only (except `/brief` which is also readable by authenticated owner sessions), outside demo mode. [Webhook triggers](#automation) use a separate route. |
| Hub discovery and pairing | `GET /api/mesh/state`, `GET /api/mesh/discover`, `POST /api/mesh/pair`, `POST /api/mesh/unpair` |
| Hub preferences and demo | `GET/POST /api/theme`, `POST /api/theme/upload`, `GET /theme-custom/{name}`, `POST /api/demo/toggle` |
| Notifications and phone onboarding | `GET/POST /api/notify/config`, `POST /api/notify/test`, `GET /api/onboarding/qr` (ticket-free IP URL) |
| PWA Web Push | Under `/api/notify/webpush`: `GET /key`, `POST /subscribe`, `DELETE /subscribe/{id}`. A secure browser context and user permission are required. VAPID identifies the sender; [RFC 8291](https://www.rfc-editor.org/rfc/rfc8291.html) encrypts notification content. The service worker opens the inbox or a validated thread link; it cannot approve requests. |
| External MCP approvals | `POST /api/approvals/external` (create), `GET /api/approvals/external` (pending), `GET /api/approvals/external/{id}` (optional `?wait=1`), `POST /api/approvals/external/{id}/respond` (`approve` or `deny`), `POST /api/approvals/external/{id}/cancel`. Creation and cancellation require the loopback owner. |
| Event stream | `GET /api/events?since=N` (SSE). `approval.external` reports external approval changes; `inbox.updated` carries the pending count; `automation.run_finished` reports sanitized automation completion metadata (`auto_id`, `auto_name`, `run_id`, `status`, `target_kind`, `notify_desktop`, plus target IDs). Re-fetch the relevant view on `room.updated` or `extensions.updated` (`{reason, version}`); these are not full snapshots. |
| Setup and Host Node (loopback owner only; blocked over tunnels) | `GET /api/setup/state`, `POST /api/setup/rescan`, `POST /api/setup/custom-acp`, `POST /api/setup/ext-dirs`, `GET /api/mesh/host-node`, `POST /api/mesh/host-node/enable`, `POST /api/mesh/host-node/code`, `POST /api/mesh/host-node/disable` |
| Windows firewall | `GET /api/setup/firewall` (primary loopback owner only; tunnels get `403`). Read-only inbound rule hints without elevation, not a reachability check. No rule changes. |
| LAN security | `/api/setup/lan-security` manages `hub.require_encryption` and `hub.lan_pair_cidrs` for the local owner. See [Mesh policy](#aead-v2-message-body-encryption). |
| SSH hosts | `GET/POST /api/mesh/ssh`, `GET /api/mesh/ssh/config-hosts`, `POST /api/mesh/ssh/probe`, `POST /api/mesh/ssh/{node_id}/reconnect`, `DELETE /api/mesh/ssh/{node_id}`. Primary loopback owner only; remote cache cleanup is opt-in. |
| Mobile and Cloudflare onboarding (loopback owner only) | `POST /api/onboarding/mobile-access`, `GET /api/onboarding/cloudflare`, `POST /api/onboarding/cloudflare/config`, `POST /api/onboarding/cloudflare/toggle`, `POST /api/onboarding/cloudflare/rescan` |
| Ephemeral compute and reverse tunnel | `POST /api/mesh/ephemeral-invite`, `GET /api/mesh/ephemeral/worker.py`, `POST /api/mesh/ephemeral/connect`, `POST /api/mesh/ephemeral/poll`, `POST /api/mesh/ephemeral/reply`, `POST /api/mesh/ephemeral/disconnect`, `GET /api/compute/{node_id}/v1/models`, `POST /api/compute/{node_id}/v1/chat/completions`, `GET /api/compute/{node_id}/snippet`, `POST /api/compute/{node_id}/bind` |
| Colab / RunPod controls | `GET /api/mesh/ephemeral/quick-tunnel`, `POST /api/mesh/ephemeral/quick-tunnel/start`, `POST /api/mesh/ephemeral/quick-tunnel/stop`, `POST /api/mesh/ephemeral/{node_id}/exec`. Primary loopback desktop only. Commands require both the `exec` scope and worker opt-in. |
| Local desktop updater (owner on a non-borrowed loopback-only listener) | `GET /api/system/update/check`, `POST /api/system/update/apply` (requires the primary token and no `Origin` header) |
| Node bootstrap | `GET /node/v1/health` (public within the IP allowlist), `POST /node/v1/pair` (code), `POST /node/v1/handshake` (v1 signed hello), `POST /node/v1/handshake/v2` ([AEAD v2](#aead-v2-message-body-encryption)). |
| Node session | `GET /node/v1/status`, `GET /node/v1/events`, `POST /node/v1/mesh/revoke` (authenticated peer revokes itself) |
| Agent dispatch | Hub `/api/nodes/{id}/agents/{adapter}/…` maps to Node `/node/v1/agents/{adapter}/…`; see the [Web UI route table](../packages/web-ui/README.md) for method and suffix details |
| Commander input | `CommanderView` already supports file drops and image paste. `GET /files` under the agent suggests workspace paths for `@file`. `GET/POST /api/templates` lists or saves slash templates; `POST /api/templates/{id}/delete` removes one without a request body. Template writes, `GET/POST /api/stt/config` and `POST /api/stt/transcribe` require a loopback owner. BYO STT sends audio to the configured transcription endpoint. |
| Local terminal | `POST /api/nodes/{id}/terminals`; under `/{terminal_id}`: `GET /stream` (SSE), `POST /input`, `POST /resize`, `DELETE` on the session itself. The lazy drawer uses ConPTY or PTY on the embedded node only. Primary loopback desktop owner required; no mobile, tunnel, remote node or demo access. |
| Search and replay | `GET /api/search`, `POST /api/nodes/{node_id}/agents/{adapter_id}/threads/{tid}/export` (Markdown or HTML; redaction on by default in the UI). |
| Single-chat Second Look | `POST /api/nodes/{node_id}/agents/{adapter_id}/threads/{tid}/second-look`. The URL identifies the source; the Hub starts a separate review at the selected target. No scoped tokens or demo mode. |
| Task Handoff | `POST /api/handoff/prepare`, `POST /api/handoff/apply` → authenticated Node `/node/v1/handoff/prepare` and `/node/v1/handoff/apply`. Not the Drop media handoff. |
| Workspace and Git | Under each agent: `GET/POST /workspaces`, `GET /git/summary` and `GET /git/diff` for a registered `workspace_id`. JSON results are bounded below 1 MiB before adding workspace fields; check `truncated` before treating a list or patch as complete. |
| Worktrees and checkpoints | Under each agent: `GET/POST /worktrees`, `POST /worktrees/prune`, `DELETE /worktrees/{task_id}`; under `/threads/{tid}`: `GET /checkpoints`, `GET /checkpoints/{seq}/diff`, `POST /checkpoints/{seq}/restore`. Forced removal (`force=True`) and restore require the primary loopback desktop owner. |
| Git actions | Under each agent's `/git/`: POST `stage`, `unstage`, `discard`, `discard/undo`, `commit`, `merge`, `merge/abort`, `push`, `pr`; GET `pr/status`. Primary loopback desktop owner only, not mobile, tunnel or demo. |
| Drop and artifacts | Add to `/api/nodes/{id}` on the Hub or `/node/v1` on the Node Agent: `POST /drop/init`, `/drop/chunk`, `/drop/status`, `/drop/finish`, `/drop/cancel`; `GET /drop/recent` and `/artifacts/{kind}/{cap_id}` |
| Shared Outbox and clips | Under `/api/nodes/{id}/drop`: `GET /outbox`, `POST /outbox/share`, `GET /download/{id}`, `POST /outbox/{id}/notify`, `DELETE /outbox/{id}`. Hub: `GET/POST /api/drop/clips`, `DELETE /api/drop/clips/{id}`. |
| Handoff and media | `POST /api/drop/handoff` stages a named file locally via `POST /node/v1/drop/handoff` or relays it via `POST /node/v1/drop/read` and `POST /node/v1/media`. Browsers can upload to `POST /api/nodes/{id}/media`, not the raw Drop read endpoint. |
| Opt-in extensions | `GET /api/extensions`, `GET /api/ext-assets/{ext}/ui/…`, `GET/POST /api/ext/{ext}/…` and `GET/POST /api/nodes/{id}/ext/{ext}/…` (Node `/node/v1/ext/{ext}/…`). The Hub checks browser access before serving assets, including gzip variants. |
| Extension management | Loopback owner, non-demo: under `/api/extensions`, `GET /catalog`, `POST /install`, `POST /scaffold`, `POST /reload`, `GET /{id}/scan`, `GET/POST /{id}/config`, `POST /{id}/toggle`, `DELETE /{id}` (managed installs). |

The public node probe returns only `ok`, `node_id`, `name`, `protocol_version` (1) and the running build's `version`.
The Hub requests **`GET /node/v1/status` with a session MAC** for the node identity, cached adapter details,
extension telemetry and `drop_enabled`. It verifies the paired ID and public key before using the snapshot.
Until then, `GET /api/mesh/state` advertises no remote engines and disables remote Drop; registry adapter
IDs are policy, not evidence of installation. There is no fallback to public health for older agents.

Both node modes use `<data-dir>/drop` for received files and `<data-dir>/artifacts` for preview grants
(relative to the Hub data directory for an embedded node). The standalone CLI accepts explicit overrides.
Both discover Codex, AGY ACP and Claude Code in that order, then optional engines independently.
The Hub's explicit AGY ACP permission bypass is local to the embedded adapter and is not propagated.

### Turn policy and worktree runtime

Agent health and mesh state expose per-policy `policy_support` where available. On `POST /turns`, omit `execution_policy` for host defaults. Explicit policies return `execution_policy` and `policy_enforcement` in the receipt. [Policy errors](../packages/protocol/fixtures/execution_policy.json) use the JSON `error` field:

- `read_only` can be enforced or advisory. The [Claude ACP preset](adapter-guide.md) and Antigravity gate ACP write requests independently of mode selection. Unsupported policies return `400 unsupported_policy`.
- `workspace_auto` requires a verified managed checkout (`400 worktree_required_for_auto`). Room `auto_edit` rejects a non-Git workspace before dispatch rather than running with host defaults.
- `full_access` requires [T3_LOOPBACK_OWNER](../packages/hub-gateway/hyperade_hub_gateway/auth_tiers.py) and the embedded local node (`403 owner_loopback_required`). Only the verified Hub call grants it in process. Paired HTTP requests cannot grant it, even on an embedded node.

Retry with the same `request_id` and policy. Changing the policy of a pending or cached turn returns `409 request_policy_conflict`. Nodes advertising `verifies_workspace_auto` resolve retries before checking the live checkout, so pruning does not invalidate a receipt. The Hub preflights older nodes.

Room reservations protect managed checkouts and their subdirectories from deletion and batch pruning. SQLite v16 backfills seat policies from permission tiers. Dispatch refreshes enforcement when reserving the seat and rejects explicitly unsupported policies; legacy adapters without declarations retain advisory prompts.

SQLite v16 adds policy fields to tasks and room seats and a `worktree_slots` table keyed by repository and task. Git Ops allocates [node-wide slots](../packages/protocol/fixtures/worktree_runtime.json) from checkout baselines, not that table. Slots 1–64 set `HYPERADE_PORT_BASE = 19000 + 10 × slot_id`; no sockets are reserved. `.worktreeinclude` entries such as `@link node_modules` share the primary directory via a Windows junction or POSIX symlink. Writes affect the source.

`GET /worktrees?workspace_id=…` includes nullable `slot_id` and `port_base` plus `linked_dirs`. Prune takes `workspace_id` and optional `target_ref` (default `HEAD`; the drawer sends the primary commit). It removes only clean, unlocked, merged managed checkouts. The Hub rejects batches containing a Room reservation. Inspect `target_ref`, `pruned` and `skipped`: `branch_not_deleted` means the checkout was removed but the branch remains.

### Project Beacon

- **BEACON-1 · Verify.** T3 loopback owner only. `PUT /api/verify-profiles` requires explicit `argv` (`null` or `[]` deletes); `0 < timeout_s <= 600` (default 120). Profiles stay in private `<data_dir>/verify-profiles.json`. `POST /api/nodes/{node}/agents/{adapter}/verify` returns redacted output or resets without running (`thread_id`, `reset_only: true`).
  - For a thread, POST reports the current zero-based round. Before returning `retry_turn`, the Hub saves `round_idx + 1` in `verify-state.json`. `GET /api/verify-profiles?workspace_id=…&adapter_id=…&thread_id=…` reports that next round. Round 2 can verify the second repair but never issues a third prompt.
  - The 256-entry LRU never evicts a broken circuit. Only a green result or explicit reset clears it. If a new failure cannot be recorded, the Hub returns `409 verify_state_full` without changing the file or issuing a repair prompt.
- **BEACON-2 · Usage and handoff.** Thread detail can include `usage_summary` (reported metrics only; absent token counts show N/A) and `quota_hint`. Commander offers handoff review only for an online suggestion; otherwise the quota notice remains.
- **BEACON-3 · Live preview.** Live direct desktop loopback HTML allows `frame-src 'self' http://127.0.0.1:*` for `LivePreviewDrawer`. Its sandboxed iframe connects directly to a worktree slot (`port_base` through `port_base + 9`), without a Hub proxy. Sharing sends only the validated URL and optional note.

## Decisions, reviews and task transfer

- **Decision inbox:** Claim a pending item as `resolving` in a transaction, dispatch outside that transaction, then persist the outcome. A competing response gets `409 approval_in_progress`. A forbidden decision (`403`) leaves the item `pending` with its original handler on both approval paths. Uncertain delivery goes to `needs_reconcile`, not an implicit approval or a blind retry. A filtered item can be declined or cancelled, never approved or answered, including through the external response route.
- **[MCP Server](../packages/mcp-server/README.md):** stdio by default, optional authenticated loopback HTTP. External approvals are live, in-memory requests mirrored in the inbox by `request_id`. A long-poll timeout can return `pending`; it never grants permission. Client disconnect cancels the request. On Hub restart, pending MCP decisions are cancelled, not revived by SSE replay. A missing response is not consent.
- **Second Look:** Review the last completed reply and optionally up to 256 KiB of diff. Only an embedded adapter that explicitly enforces read-only execution without permission bypass qualifies for `enforced`. With `prompt_only`, the agent can still write. Cross-node or permission-bypass targets require `confirm_target`. Unsafe paths are omitted; surviving diff text is not scrubbed. Suspected secrets require a separate `confirm_sensitive` before sending.
- **Handoff:** Inspect the redacted JSON (`repo_ref`, `done_items`, `next_step`, `patch_sha256`) and optional patch, not raw logs or environment data. `patch_sha256` and the byte count provide an integrity check, not sender authentication. Apply in an isolated worktree unless the same source workspace is verified.
- **Extensions:** Catalog installs verify the archive SHA-256, scan the extracted tree (including Python AST) and start disabled by default. Review the directory hash and findings before enabling. A changed tree needs renewed trust. [`modules/.gitattributes`](../modules/.gitattributes) pins text under `modules/` to LF so checkout line endings do not change official module hashes. [Extension code](extension-agent-guide.md) runs in process; the scan is not a sandbox. For example, `@rag` queries `POST /api/ext/local-rag/context`; only attach content you intend to share with the target CLI.
- **Optional modules:** Manage provider URLs and API keys in the [`model-gateway`](../modules/model-gateway/README.md) panel. Its `config_schema` covers the forwarding switch (`enabled`), initial channel (`active_channel`) and default timeout (`timeout_s`). The first version of [`issue-tracker`](../modules/issue-tracker/README.md) lets you pull issues, preview tasks and copy prompts for Commander. It does not create worktrees.
- **SSH and WSL:** Verify the OpenSSH host key before bootstrap. The Hub pins the remote Python interpreter, verifies the node archive and restricts rollback to a previously verified, compatible archive. The node listens on remote loopback behind an SSH forward. Setup lists only running WSL distributions (`wsl_running`) and never enters a stopped distribution to probe it.

## Room collaboration and Automation

The Hub keeps a separate ledger in the same local SQLite database, not in the SSE replay stream. **v12** records rooms, seats, tasks and messages. **v13** compacts live deltas into `room_stream_snapshots` by room, seat and stream. Room compaction never physically deletes rows from `events`. The normal global replay retention policy still applies. Only the local loopback owner may grant `full_access` on the embedded node. The Hub checks epochs before dispatch and pauses unattended work at the turn limit.

### Seat isolation and review

Non-read-only seats in Git repositories use separate worktrees. Read-only seats and eligible local non-Git workspaces may use the original workspace. Normal removal checks `git status --porcelain` first; a dirty worktree stays in place with `409 dirty_worktree`.

If concurrent seats in a room would use overlapping workspace roots on the same node, the Hub rejects the batch before dispatch with `409 workspace_conflict`. This includes multiple `read_only` seats sharing one source workspace. Both `read_only` and `plan` request `execution_policy: read_only` on capable adapters. Prompt-only guidance does not prevent writes.

In `divide`, seats split implementation and review. In `independent`, only questions without an explicit `@` seat mention enter `blind_collect`. Explicit mentions route the question to the named seats instead. Blind isolation is limited to Room messages, peer questions via Room MCP, search and `/made`. It is not an OS-level filesystem sandbox. After collection, the lead seat synthesizes the answers.

The SVG map hides peer links during blind collection. Chronicle reads recorded events from `GET /api/rooms/{id}/chronicle`, not just the current map or loaded messages. It groups milestones into 5m windows and collapses windows that ended over 30m ago. A page is not a complete audit trail.

### Room MCP

The `claude-code` and `codex` adapters use temporary per-turn configuration to launch the [Room MCP server](../packages/mcp-server/README.md#room-tools-stdio-only) with `--room-only --room-token-file <path>`. It exposes only five seat tools over **stdio**, not the general MCP tools or an HTTP listener. All five return JSON objects in `structuredContent`; `hyperade_room_peers` returns `{"peers": [...]}`.

The Hub binds a high-entropy opaque token in memory to the room, seat, `room_epoch` and `seat_epoch`. Requests from the MCP server to the Hub carry `X-HyperADE-Room-Epoch` and `X-HyperADE-Seat-Epoch`. Tool arguments cannot choose a new identity. The Hub rejects stale bindings.

SQLite schema v14 adds `room_budgets` and `room_wait_edges`. All seats share a budget of 20 questions requiring replies per root user message. This is separate from the room's turn limit. Before blocking, the broker runs DFS over live wait edges to detect multi-hop cycles such as A → B → C → A. It returns the cycle instead of waiting indefinitely. A timeout is never approval.

### Automation

SQLite schema v15 adds `automations`, `automation_runs` and `webhook_nonces` for rules, run history and replay tracking; SQLite schema v17 adds nullable `automations.schedule_json` for structured fixed-time schedules and notification routing; SQLite schema v18 adds nullable `automation_runs.digest_json` storing sanitized brief metadata (`excerpt`, `target_adapter`, `node_id`, `thread_id`, `fallback_from`, `error_code`) without raw tokens, environment dumps or logs. Only two triggers are supported:

- `interval` ≥ 60s for scheduled runs, optionally paired with a `schedule` object (`daily`, `every_days`, `weekdays`, or `interval_only`) evaluated in local wall-clock time. Fixed-time modes catch up missed same-day runs after late boot, skip misfires when created after that day's target time, and auto-fill `interval_s = 86400` when omitted.
- `POST /api/webhooks/{id}` with HMAC-SHA256 verification. `custom_v2` binds the rule ID, timestamp, nonce and raw body; `github` verifies the raw body against `X-Hub-Signature-256`. Tunnel requests get `403` by default. Enabling a tunnel for a rule does not waive authentication. Webhooks only accept `schedule` notification flags (`mode: "webhook"`, `notify_desktop`, `notify_mobile`), never fixed-time fields.

Owners can trigger an immediate manual test run via `POST /api/automations/{id}/run` (empty body or `{}`), even for disabled, fixed-time or webhook rules. Manual runs record `dedupe_key = "manual"`, still enforce `max_concurrent` and `max_runs_per_hour`, and do not advance `last_triggered_at`. Adapters propagate structured `rate_limited` failures with optional `retry_after_s` / `retry_at` hints, and the web UI records session-scoped adapter cooldowns (defaulting to 15 minutes when no hint is supplied). When a thread automation rule with `schedule.fallback_on_429` enabled encounters a `429` / rate-limit failure (or dispatch unavailability) and has a resolvable workspace, the Hub automatically retries once on the next online local fallback adapter (preferring `fallback_adapter_id` when configured) before marking the run failed, recording `fallback_from` in `digest_json`. `GET /api/automations/brief` returns recent runs and sanitized digests to authenticated owners (including over LAN, Tailscale and Cloudflare Tunnel, while rejecting Bearer/scoped tokens, demo mode and write methods) for mobile and desktop Morning Brief views. When a run finishes, the Hub dispatches external/mobile notifications only when `notify_mobile` is enabled (legacy rules without `schedule_json` keep mobile dispatch enabled) and broadcasts a sanitized `automation.run_finished` SSE event without prompts, headers or adapter output. On Windows, the desktop shell accepts `desktop_notify:` WebView2 messages to show native tray balloon notifications and navigates back to a validated `#...` route hash via `hyperade:navigate-hash` on balloon click.

Webhook secrets live in private `automations-secrets.json` storage, outside rule records. The `.worktreeinclude` copy policy excludes that file. Only explicit `inject_memory=true` allows local workspace `SOUL.md` and `MEMORY.md` to enter the prompt as redacted reference text (16 KiB total). Treat webhook content as untrusted input. Automation never pushes or merges automatically.

## Local anti-hijack: prove the listener before sending credentials

[Loopback Auth](../packages/loopback-auth/README.md) stores a 64-hex-character token under a restricted Windows DACL or in an owner-only POSIX `0600` file. For instance, the Windows default is `%LOCALAPPDATA%\HyperADE\loopback.token`. The client sends a fresh `X-HyperADE-Nonce` to `GET /api/health`. The Hub returns one `X-HyperADE-Proof`: HMAC-SHA256 keyed by the ASCII token over `hyperade-health:` followed by the nonce. The token itself is not sent in the probe. Finding an HTTP listener on the expected port is not proof of identity.

The browser helper requests a ticket on the **same verified HTTP connection** and will not reconnect after the proof. The Hub redeems that single-use, 30-second ticket for an `HttpOnly`, `SameSite=Strict` cookie and redirects to a clean URL. Keep both token and ticket out of logs. The [Windows shell](../packages/desktop-shell-win/README.md) uses the same verified probe connection to exchange a one-use browser ticket before WebView2 navigates to the Hub, rather than injecting durable tokens into generic WebView requests. That startup check does **not** bind each subsequent WebView2 connection to the probe socket, and the protocol is not protection against token theft or a live relay.

The shell starts its own backend inside a Windows **Job Object** (`JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`) with `--parent-stdin` and an unnamed stdin pipe, or reuses a Hub that proves its identity. Closing the pipe on shell exit lets a shell-owned Hub shut down cleanly on EOF, and closing the Job handle guarantees the OS reaps any remaining child processes even if the shell crashes. A reused external Hub is not placed in the Job and is not stopped. The standalone Node Agent also exposes `--parent-stdin` for embedding hosts that use the same EOF convention.

Adapters supervise their owned CLI processes using Windows Job Objects or POSIX process groups. They do not take ownership of unrelated agent or desktop processes.

## Mesh: authenticate once, then MAC each request

1. **Pair on a protected hop.** Tailscale discovery yields candidates, not trusted nodes. A one-time six-digit code expires after 60 seconds or five failed attempts. The peers exchange Ed25519 public descriptors; confirm keys out of band. On a non-loopback pairing request the Node Agent checks the advertised peer IP against the TCP source. Keep the identity key and peer registry private; an existing node ID on the Node Agent is not silently re-pinned.
2. **Establish a session in 1 RTT.** The initiator and responder sign their hellos with pinned [Ed25519 (RFC 8032)](https://www.rfc-editor.org/rfc/rfc8032.html) identities. Fresh ephemeral [X25519 (RFC 7748)](https://www.rfc-editor.org/rfc/rfc7748.html) shares and transcript-bound HKDF-SHA256 derive a session ID and key. Separate initiator-to-responder and responder-to-initiator HMAC-SHA256 keys prevent a MAC for one direction from being used in the other. The responder confirms that the initiator has the session key when it sees the first valid MAC. Sessions default to 30 minutes and can expire or be evicted earlier if revoked or at capacity.
3. **Bind the request.** The MAC covers session ID, method, exact raw path and query, timestamp, nonce, and the selected payload digest. Handshake and request verifiers check a default ±60-second wall-clock window and reject replayed nonces. Replay state is in memory and bounded; when the live nonce cache fills it rejects new nonces, rather than dropping still-live entries. Only the read-only `GET /node/v1/agents/{adapter}/health` diagnostic also accepts a legacy paired Ed25519 signature. Invalid session auth is never retried as Ed25519. The full node status and Drop chunks always require a session MAC.
4. **Revoke & Unpair.** The Hub removes the local paired peer and attempts authenticated remote revocation. An unreachable peer is removed locally only; treat `remote_revoked: false` as no confirmation. The adapter snapshot is taken via the existing authenticated pairing, and only valid adapter IDs on a paired target can be used in remote routes.

**Mesh v1 authenticates requests; it does not encrypt bodies or sign HTTP responses.** Forward secrecy applies to session keys derived from ephemeral shares, not to payloads on an unprotected transport. Use a protected transport such as Tailscale. [Mesh Auth](../packages/mesh-auth/README.md) v1 needs no external Python package; Ed25519 can use `cryptography` when importable. The stdlib-only curve code is not constant-time and does not promise memory erasure.

### AEAD v2 message body encryption

With `PREFIX = /node/v1`, the Node supports both v1 `POST {PREFIX}/handshake` and v2 `POST {PREFIX}/handshake/v2`. The latter negotiates [RFC 8439](https://www.rfc-editor.org/rfc/rfc8439.html) ChaCha20-Poly1305 for request and response **bodies**. It does not hide the URL or HTTP headers, replace pairing, or change the public Node protocol prefix.

For direct LAN connections, restrict pairing to trusted private networks with `hub.lan_pair_cidrs`. `POST {PREFIX}/pair` exchanges the code and node identities over HTTP before an encrypted session exists. Enable optional crypto on both ends for subsequent LAN Mesh sessions. Where `hub.require_encryption` requires v2, the Hub must not retry with v1.

| Condition | Hub / Node behavior |
| --- | --- |
| `lan` | Require AEAD v2 with no v1 fallback. A missing v2 route (`404`/`405`) fails with `502 encryption_required`. If either end lacks the crypto backend, the handshake fails with `501 optional_crypto_required`. |
| Protected transport (`loopback`, `tailscale`, `ssh` or `reverse_tunnel`) when policy permits v1 | A Hub without `cryptography` may start with v1. Otherwise it tries v2 first. Only a `404` or `405` from the v2 route permits a v1 retry. Authentication failures, a Node's `501 optional_crypto_required` and other errors never trigger fallback. |

Frames authenticate the session, direction, method, raw target, status, stream ID and frame order. For bodyless `204`, `205` and `304` responses the Node sends outer HTTP `200`, carries the real status in `X-HyperADE-Inner-Status` and authenticates it with an empty `FINAL` frame. The Hub restores the inner status only after verification; the header alone is not trusted.

**Mixed deployments: upgrade Node first, then Hub** when enabling optional crypto. An old Node may reject `/handshake/v2` with a status other than `404` or `405`, blocking negotiation even on a protected link.

## Drop v2: bounded streaming and no overwrite

The receiver accepts sequential chunks at the confirmed offset: **8 MiB** by default, **16 MiB** maximum, **100 GiB** per file. **64 KiB** is the [Drop engine](../packages/drop-v2/README.md) read/write buffer, not an end-to-end Hub memory bound. The Hub keeps standard **8 MiB** chunks in memory while hashing (avoiding temporary disk writes) and spools larger chunks up to 16 MiB; it signs the session ID, offset, length, and content digest as metadata. The Node Agent hashes bytes while writing the partial file; a mismatch does not advance the committed offset. Clients must bind destination and byte range using either signed metadata mode or signed query-parameter content mode.

`finish` exposes a name only after all declared bytes arrive. On Windows, an anchored handle-based rename does not replace an existing file; path checks reject junctions and other reparse points and verify 8.3 short-name expansion under a pinned parent. On POSIX the engine uses descriptor-relative, no-follow operations and publishes with a hard link that fails on collision, then removes the partial name. A collision gets a new name rather than overwriting the existing destination. Use a trusted local receive directory and apply quotas in the host. Atomic publication is not a power-loss durability guarantee, and a lost response does not undo a published file.

After an interrupted chunk the browser posts `{ "session_id": "…" }` to `/drop/status` (never in the URL), backs off if the receiver is busy, and resumes from the committed offset. After bounded retries, the queue can resume while the tab retains the file and the receiver still has the session. A lost `finish` receipt is not success and does not trigger automatic cancellation.

## Artifact Sandbox: grant a file, never a directory

The [Artifact Sandbox](../packages/artifact-sandbox/README.md) mints expiring bearer URLs for allowed files under trusted roots. The Hub route is `/api/nodes/{node_id}/artifacts/{kind}/{cap_id}`; remote reads go to `/node/v1/artifacts/{kind}/{cap_id}`. The path policy rejects symlinks, reparse points, hard-linked files, and sensitive names, including `state_5.sqlite*`, `.env*` (specifically `.env` and `.env.*`), key files such as `.key`, `.pem` and `.pfx`, `.ssh`, and `nodes.json`. Do not grant roots that contain private data: these rules are not a general secret detector, and link projection is not transcript redaction.

HTML receives a strict, deny-by-default CSP: no connections or form submissions, same-origin frame ancestors only, and allowances for self-contained previews, including inline scripts, eval, and blob scripts. The UI uses `sandbox="allow-scripts"` **without** `allow-same-origin`, plus `referrerpolicy="no-referrer"`. Allow the file only inside that sandbox, not as top-level HTML or inserted into the app DOM. Images have a separate policy (including a restrictive SVG CSP); downloads are attachments. The Hub verifies the remote artifact's raw header pairs before forwarding the allowed security headers, including `nosniff` and `private, no-store`. This is not general network isolation.

## Optional ingress: Cloudflare Access RS256

Keep the Hub on loopback unless you need remote browser access. Tailscale-direct mode checks the actual TCP source against configured CIDRs and checks Host/Origin; it does not add a per-user login for non-loopback clients. Restrict who can reach it at the network layer. Neither ingress mode uses forwarded IP headers for authorization.

The `hub.cloudflare_access` object in the [node registry schema](../packages/protocol/schemas/nodes.schema.json) supports `enabled`, `issuer`, `aud`, and `owner_email`. When enabled, non-loopback requests beyond the health probe must pass the IP/ingress checks and supply a valid `Cf-Access-Jwt-Assertion`. The [verifier](../packages/hub-gateway/hyperade_hub_gateway/access.py) validates RS256 against cached RSA keys from the configured HTTPS issuer, checks `iss`, `aud`, `nbf`, and `exp`, and requires the configured owner email. See [Cloudflare's JWT validation documentation](https://developers.cloudflare.com/cloudflare-one/access-controls/applications/http-apps/authorization-cookie/validating-json/) for the header and signing-key source. Keep the origin off the public internet and put the proxy on an explicitly allowed, trusted non-loopback address; loopback follows the separate local-token policy. Access gates the browser-facing Hub, not Node Agent transport or adapter permissions.
