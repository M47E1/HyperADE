# Changelog

## [Unreleased]

**Target: `v1.0.0` — pending final release approval.** The versions below group development milestones, not published tags. `main` now includes SQLite schema v15, 11 official optional modules, Room orchestration, Room MCP, Automation and Mesh AEAD v2.

### Added

- **v0.6.1 — Decisions and review.** One “Waiting for your decision” inbox for adapter questions, approvals and external MCP approvals. Single-chat Second Look reviews a completed reply with an optional diff. A three-part digest summarizes task status. The local `made` API lists explicitly allowlisted outputs.
- **v0.7.0 — Desktop and mobile.** Commander gains `@file` suggestions, slash templates, bring-your-own speech transcription (BYO STT) and a lazy local ConPTY/PTY terminal. The PWA supports opt-in RFC 8291 Web Push. Linux menu entries and macOS launcher scripts complement the Windows installers. New optional modules: `quota-panel` and `bot-bridge`.
- **v0.8.0 — Multi-agent rooms and automation.** Rooms support `divide` for work and review, `independent` for blind collection and synthesis, five Room MCP tools, seat permission tiers and an unattended turn limit. Room MCP requires stdio via `hyperade mcp --room-token-file <file>` or `HYPERADE_ROOM_TOKEN`; this release candidate does not automatically inject per-turn tokens into third-party CLI subprocesses. Non-read-only seats in Git repositories use separate worktrees. Read-only seats and eligible local non-Git workspaces may use the original workspace. Automations run on an `interval` (≥ 60s) or a webhook.
- **v0.9.0 — Room visibility and optional integrations.** The SVG RoomMap shows seat interactions. Chronicle groups milestones into 5m windows and folds groups older than 30m. `design-picker`, `issue-tracker`, `cloud-vm-recipes` and `model-gateway` bring the catalog to 11 official optional modules.
- **v1.0.0 preparation.** [Bilingual promotional storyboard](media/promo-v1/storyboard.md), [community adapter live-test form](.github/ISSUE_TEMPLATE/adapter-live-test.yml), refreshed [English](README.md) and [Simplified Chinese](README.zh-CN.md) guides, and [architecture notes](docs/architecture.md). No rendered video is bundled.

### Changed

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

### Security

- **Approvals and files.** A timeout never grants permission. Filtered requests cannot be accepted or answered. Downloads recheck `made` fingerprints. Handoff `patch_sha256` is an integrity check, not proof of origin. SSH pins the interpreter and restricts archive rollback.
- **Room and Automation safeguards.** Only the local loopback owner can grant `full_access` on the embedded node. Room MCP limits questions and rejects multi-hop wait cycles. Webhooks require `custom_v2` or `github` HMAC-SHA256 verification; tunnel access is off by default. Local `SOUL.md` / `MEMORY.md` injection is opt-in, redacted and limited to 16 KiB combined. Automation never pushes or merges automatically.
- **Optional crypto.** `hyperade[crypto]` (`cryptography>=42,<45`) enables Web Push and, with Mesh AEAD v2, RFC 8439 ChaCha20-Poly1305 body encryption. **Upgrade Node first, then Hub** in mixed deployments. Older nodes may reject `/handshake/v2` with a status other than `404` or `405` and block negotiation. LAN or `require_encryption=true` never permits silent fallback.

### Known Deferred

- Native macOS/Linux shells and UI languages 3–6 are deferred to later versions. Use Python 3.10+ with a desktop entry or browser on macOS/Linux. The current UI languages are English and Simplified Chinese.
