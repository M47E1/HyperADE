# Changelog

## [Unreleased]

### [1.0.0] — pending manual publication

The versions below group development milestones, not published tags. The Hub, Node Agent, MCP server and Windows shell now report 1.0.0. Wire versions and module versions are unchanged.

**Before upgrading**, stop the services and back up the complete Hub and Node data directories. Rename custom ACP entries that conflict with the reserved IDs `goose`, `auggie`, `cline` and `copilot`. Upgrade Nodes before the Hub. Never downgrade in place on a shared or migrated data directory; restore the matching backup separately. See [upgrade instructions](docs/packaging.md#install-or-upgrade).

#### Added

- **v0.6.1 — Decisions and review.** One “Waiting for your decision” inbox for adapter questions, approvals and external MCP approvals. Single-chat Second Look reviews a completed reply with an optional diff. A three-part digest summarizes task status. The local `made` API lists explicitly allowlisted outputs.
- **v0.7.0 — Desktop and mobile.** Commander gains `@file` suggestions, slash templates, bring-your-own speech transcription (BYO STT) and a lazy local ConPTY/PTY terminal. The PWA supports opt-in RFC 8291 Web Push. Linux menu entries and macOS launcher scripts complement the Windows installers. New optional modules: `quota-panel` and `bot-bridge`.
- **v0.8.0 — Multi-agent rooms and automation.** Rooms support `divide` for work and review, `independent` for blind collection and synthesis, five stdio-only Room MCP tools, seat permission tiers and an unattended turn limit. In v1.0.0, users cannot attach an MCP client to a running room via the CLI or UI. Non-read-only seats in Git repositories use separate worktrees. Read-only seats and eligible local non-Git workspaces may use the original workspace. Automations run on an `interval` (≥ 60s) or a webhook.
- **v0.9.0 — Room visibility and optional integrations.** The SVG RoomMap shows seat interactions. Chronicle groups milestones into 5m windows and folds groups older than 30m. `design-picker`, `issue-tracker`, `cloud-vm-recipes` and `model-gateway` bring the catalog to 11 official optional modules.
- **v1.0.0 preparation.** [Bilingual promotional storyboard](media/promo-v1/storyboard.md), [community adapter live-test form](.github/ISSUE_TEMPLATE/adapter-live-test.yml), refreshed [English](README.md) and [Simplified Chinese](README.zh-CN.md) guides, and [architecture notes](docs/architecture.md). No rendered video is bundled.
- **Release builds.** Windows and portable bundles include a prebuilt SSH Node Agent and its SHA-256. The workflow prepares a draft with 11 standalone module archives (each with the MIT license), a tag-pinned registry and a Homebrew formula for the Commercial portable archive. `SHA256SUMS.txt` covers every payload.

#### Changed

- **v0.6.1–v0.7.0.** CLI discovery distinguishes missing tools, timeouts and nonzero exits. Windows firewall checks are read-only; WSL discovery skips stopped distributions. Drag-and-drop uploads and image paste were already built into `CommanderView`.
- **SQLite migrations through v15.** The Hub now migrates its local database to schema v15. These schema versions are independent of product releases.

  | Schema | Persistent state |
  | --- | --- |
  | v9 | Unified inbox decisions and settlement status (`decision_items`). |
  | v10 | Allowlisted outputs and fingerprints (`task_artifacts`), plus digest indexes. |
  | v11 | Web Push subscriptions (`push_subscriptions`). |
  | v12 | Room ledger: rooms, seats, tasks and messages. |
  | v13 | Active stream compaction in `room_stream_snapshots`, separate from SSE replay. |
  | v14 | Shared question budgets and wait edges (`room_budgets`, `room_wait_edges`). |
  | v15 | Rules, run history and replay tracking (`automations`, `automation_runs`, `webhook_nonces`). |

- **v1.0.0 packaging target.** Windows Lite ZIP `< 2.5 MiB` excluding system runtimes. The core keeps `dependencies = []` and Lite runs with `python -S`. MIT-licensed source; the `-commercial` build excludes non-commercial portraits and retains [third-party notices](THIRD_PARTY_NOTICES.md).

- **Room MCP clients.** All five stdio-only tools return JSON objects in `structuredContent`. Read the list from `hyperade_room_peers` as `{"peers": [...]}`, not a bare array. Per-turn Room MCP token injection into third-party CLIs and the full CLI/UI token attachment workflow are scheduled for `v1.0.1`.

#### Security

- **Approvals and files.** A timeout never grants permission. Filtered requests cannot be accepted or answered. Downloads recheck `made` fingerprints. Handoff `patch_sha256` is an integrity check, not proof of origin. SSH pins the interpreter and restricts archive rollback.
- **Room and Automation safeguards.** Only the local loopback owner can grant `full_access` on the embedded node. Room MCP limits questions and rejects multi-hop wait cycles. Webhooks require `custom_v2` or `github` HMAC-SHA256 verification; tunnel access is off by default. Local `SOUL.md` / `MEMORY.md` injection is opt-in, redacted and limited to 16 KiB combined. Automation never pushes or merges automatically.
- **[Optional crypto](docs/packaging.md#optional-crypto).** `hyperade[crypto]` (`cryptography>=42,<45`) enables Web Push and Mesh AEAD v2 (RFC 8439 ChaCha20-Poly1305 body encryption). The standalone launchers (`HyperADEShell.exe`, `install.sh`, Homebrew and `hyperade desktop`) start Python with `-I -S -B`. To use the extra, run `pip install '.[crypto]'` from the source checkout and start the Hub with that environment's standard Python interpreter.
- **LAN Mesh sessions.** Pair only on a trusted network: the initial HTTP exchange is unencrypted. Subsequent LAN sessions require AEAD v2 on both ends. LAN never permits silent fallback to v1. **Upgrade Node first, then Hub** in mixed deployments. Older nodes may reject `/handshake/v2` with a status other than `404` or `405` and block negotiation.

#### Platform and language support

- macOS and Linux ship the CLI + PWA. Native desktop shells are deferred to v1.1; community contributions are welcome.
- Only Simplified Chinese (`zh-CN`) and English (`en`) are maintained.
