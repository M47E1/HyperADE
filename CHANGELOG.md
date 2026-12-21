# Changelog

## [1.4.0] — 2026-12-22

#### Project Clarity — Agent-Ready zero-manual configuration

- **Environment-aware AI setup kit.** Added `agentReady.ts` (zero dependencies) with one-click environment-aware prompt copy, direct handoff to the local primary assistant (`#commander`), and clipboard JSON auto-fill with markdown fence stripping, schema validation and single-box paste fallback.
- **Zero-manual setup surfaces.** Applied the Agent-Ready loop across Cloudflare public ingress (`QrModal`, hiding install commands when `cloudflared` is present and collapsing the 5-step guide), multi-channel notifications (`NotifyPanel`, collapsing the add form when channels exist), SSH remote hosts (`SshModal`, auto-defaulting display name from host) and `BuildWithAgentModal`.

#### 429 dual-track governance & SQLite schema v18

- **Frontend real-time relay.** Classified upstream 429 / quota-exhausted / rate-limit errors into plain-language recovery cards with per-adapter cooldown tracking (`cooldown.ts`), countdown badges, one-click context relay to a healthy adapter and an opt-in auto-switch toggle.
- **Backend automation fallback & brief API.** Lossless SQLite migration to schema v18 adding nullable `automation_runs.digest_json` (sanitized excerpt, target metadata, fallback provenance and error code — never tokens, env or raw logs); daily automations automatically fall back to healthy adapters on 429 with `retry_after_s` handling, and `GET /api/automations/brief` serves 24h run summaries.

#### Three-part boarding-pass "Morning Brief"

- **Mobile home boarding pass.** Replaced the standalone mobile triage card with a lazy-loaded three-part `MorningBrief` (`Waiting for your decision`, `Today's automation brief` and `Quick drop / send to PC`), strictly hiding empty sections with zero placeholder space.
- **Desktop control room strip.** Mounted a lazy-loaded, single-row `MorningBriefStrip` below the desktop `Statusline` in `TopologyView` when live pending decisions or 24h automation runs exist, collapsing to `null` (0 space) when idle.

#### Commander decluttering, idle noise removal & plain-language copy

- **Commander & idle views.** Trimmed the Commander top bar to three primary actions (moving secondary tools into the `···` menu), lifted forced worktree locks in non-Git workspaces, added one-click recovery hints on common errors, and hid idle meters and empty queues on Topology and Drop views.
- **Plain-language copy & protected signatures.** Replaced engineering jargon and binary-prefix abbreviations with clear Chinese and English phrasing across the UI while keeping all permanent UI signatures intact (`v8` `-14°` skewed theme swatches, global `Hyper ADE · v1.4.0` corner watermark with local-footer deduplication, minimal top bar, `Swarm (Beta)` / `蜂群（测试中）`, and zero left accent borders).

## [1.3.0] — 2026-12-22

#### Project Edge & permanent UI signatures

- **Chamfer craft & UI signatures.** Unified chamfer geometry and `1px` top-light closed micro-bevel craft across the main workspace, modals and extension panels, with mirrored top-bar chamfers and zero left accent borders site-wide.
- **Minimal top bar & watermark.** Kept the top bar minimal (`🔍 Start`, three permanent `v8` `-14°` skewed theme swatches, and `⚙`) alongside a permanent bottom-right `Hyper ADE · v1.3.0` corner watermark that auto-deduplicates where local footers show the version.

#### `🔍 Start` command hub, onboarding & Swarm naming

- **`🔍 Start` command hub.** Consolidated quick actions, device/compute connection, theme/sprite toggles and bottom-anchored global search into `🔍 Start`, hiding quick cards while typing a query.
- **Onboarding & Swarm naming.** Streamlined first-run onboarding to 3 screens × 2 items, and renamed multi-agent room navigation to `Swarm (Beta)` / `蜂群（测试中）` (`Swarm` / `蜂群` on mobile).

#### Daily Automation Console (SQLite schema v17)

- **Fixed-time schedules.** Lossless SQLite migration to schema v17 adding `automations.schedule_json`, paired with visual zero-JSON cascading forms supporting daily, every-N-days and weekday fixed-time schedules (default `09:00`), late-boot same-day catch-up and same-evening creation misfire protection.
- **Manual runs & native alerts.** Added `POST /api/automations/{id}/run` one-click manual test runs, sanitized `automation.run_finished` SSE events, Windows native tray balloon notifications with route navigation on click, and mobile notification unlock gated on phone connectivity.

#### Unified File & Text Drop (`Unified Drop`)

- **Unified Drop bay.** Merged resumable chunked file uploads, page-level `Ctrl+V` smart paste (guarded when dialogs are open) and an inline quick-text compose bar (auto-converting payloads over 64 KiB into `.txt` uploads) into one drop bay, with unified file and text history and search.

#### Settings Center, silent auto-update, proxy SSOT & adapters

- **Settings & silent auto-update.** Redesigned Settings Center with Codex/iOS-style single-column grouped rows, live bilingual search filtering and an in-app UTF-8 license modal; enabled background silent update checks and preparation by default.
- **Proxy SSOT, Windows git & adapters.** Unified safe system proxy resolution in `hyperade_notify.proxy` (bypassing slow stdlib reverse-DNS `proxy_bypass`), fixed Windows `git status` spawning with `stdin=DEVNULL` and `CREATE_NO_WINDOW`, passed through real stream token usage and refined 429 quota classification in adapters, and updated `info-feed` chamfer geometry and module registry hashes.

## [1.2.0] — 2026-12-21

#### Project Beacon

- **Verify.** Save a local workspace check, review redacted results and send up to two repair prompts before manual intervention.
- **Usage and handoff.** See reported token counts and duration in Commander. A quota failure offers a preselected handoff target, including after reload.
- **Live preview.** Preview a local worktree on one of its ten slot ports and share the URL with the thread.
- **ACP.** Gemini CLI and OpenCode guard writes in `read_only` and classify 429 and rate-limit RPC errors for handoff.

#### Desktop, pairing and reliability

- **Reload.** F5, Ctrl+R and the native reload control preserve the current route and ask before discarding unsaved input or interrupting an active turn.
- **Pairing.** Diagnostics distinguish busy ports, restricted addresses, unavailable interfaces and offline devices. Read-only status checks leave active challenges intact. Paired and candidate lists show exact discovered device labels and distinguish mutual links from one-way links with their direction.
- **Sessions and uploads.** Expired browser sessions now show an HTML `401` recovery page instead of raw JSON. Folder drops require confirmation before upload. Commander keeps drafts and staged handoff attachments per target across project, engine and tab switches.
- **Adapters.** Codex thread listing handles slow starts with bounded retries and timeout fallbacks. Imported Agy sessions omit wrapper and model metadata from titles and block sending until a workspace is bound.

#### Web UI and layout

- **Layout.** Minimal topology cards no longer use left accent bars, and labels no longer overlap in dense topology clouds. Settings and Rooms scroll independently beneath a pinned top bar. Offline and reconnecting banners no longer compete for space.
- **Interaction.** Modal headers stay pinned, and backdrop clicks no longer discard unsaved edits. Closing palettes and overlays restores focus and text selection. Narrow columns show compact engine labels. The command palette now includes Rooms and Automations. The `info-feed` keeps its scroll anchor and filters across refreshes.

## [1.1.0] — 2026-12-21

#### Project Aegis

- **Execution policy.** Keep host defaults or choose `read_only`, `workspace_auto` or `full_access` per turn. Commander distinguishes enforced read-only from prompt-only guidance. The new `claude-acp` preset is separate from native Claude Code.
- **Worktrees.** Share dependency directories with `@link` junctions or symlinks, assign port slots and batch-prune clean, merged worktrees.
- **Review and triage.** Annotate individual Diff lines or ranges for rework or Second Look. The mobile triage card brings the next pending inbox decision to the home screen.

## [1.0.2] — 2026-12-21

#### Windows desktop

- **Hub ownership.** `--external-hub` or `ExternalHubOnly` makes the shell wait for an external Hub without starting a managed one. Explicit `--demo` ignores the `ExternalHubOnly` preference. Outside external-only mode, `start_managed_hub` lets the user explicitly switch to a managed Hub.
- **Recovery and diagnostics.** The shell automatically restarts a managed Hub at most twice in a rolling 60-second window. It records sanitized stderr summaries, not raw output, in a 256 KiB log with one rotating backup. `F5` and `Ctrl+R` reload the desktop view.

#### Hub and launchers

- **Web assets.** `GET /api/mesh/state` exposes `AssetCache.build_id` as `web_build_id`. Expected client disconnects no longer print server tracebacks.
- **Hub launch.** With the default flags and the same interpreter, `relaunch_hub` stays in process and preserves access to `site-packages`.

#### Codex and Commander

- **Workspaces.** Codex lists workspaces across multiple roots. Commander matches projects by ID or path and reports validation errors when creating a project.
- **Host permissions.** Only the exact host setting `HYPERADE_CODEX_FULL_ACCESS=1` starts new resident and Room Codex processes with `danger-full-access` and `approval_policy=never`. This also affects requests from paired devices. Regression tests check that other values leave Codex defaults intact.

#### Web UI

- **Controls.** Five CSS cascade layers (`@layer reset, tokens, base, components, views;`) replace hand-minified rules and give buttons and dialogs a consistent style order. Non-landing form styles load on demand to keep initial JS + CSS below the 60 KiB gzip budget.
- **First run and navigation.** Onboarding retains its step when paused for setup. The desktop uses one disconnect banner and one trailing `[+]` extension slot in the navigation bar. `UpdateModal` and `DecisionInbox` render outside the page header.
- **Stale assets.** If a lazy chunk returns 404 after a build change, the connected UI uses `sessionStorage` to limit automatic reloads to one per new build per tab.
- **Visual checks.** Chrome DevTools Protocol tests check computed styles for horizontal overflow, left accent borders, button surfaces, text contrast and short Chinese labels. Coverage includes English and Chinese onboarding, desktop Topology screenshots in `dark`, `light` and `geek`, Commander approvals, the Decision Inbox and a 390 × 844 mobile viewport.

## [1.0.1] — 2026-12-20

**Upgrade notes**

- **Optional crypto.** `HyperADEShell.exe`, the `install.sh` and Homebrew launchers, `hyperade up` and `hyperade hub` now honor `hyperade crypto enable`. The Hub uses `-I -B` with the verified private virtual environment and falls back to `-I -S -B` when crypto is not enabled.
- **`bot-bridge` upgrade required.** If you installed `bot-bridge` on v1.0.0, upgrade to or reinstall `bot-bridge 0.2.0` from `hyperade-mod-bot-bridge-0.2.0.tar.gz` to match the new official SHA-256 pin.
- **Room approvals (non-blocking).** Retrying a cancelled Room approval through `bot-bridge` returns `409 decision_failed`. The approval stays cancelled.

#### Room MCP and adapters

- **Isolated seats.** The [Room launch profile](packages/mcp-server/README.md#room-tools-stdio-only) (`hyperade mcp --room-only --room-token-file <path>`) exposes only five Room tools over stdio, not general Hub tools or HTTP transport. Requests carry `X-HyperADE-Seat-Epoch` and `X-HyperADE-Room-Epoch` so stale bindings cannot act on a new seat or room.
- **Per-turn setup.** The `claude-code` and `codex` adapters pass temporary MCP configuration to supported Room turns without changing the user's CLI settings. The MCP server rejects ambiguous launch options and serializes concurrent responses.

#### Room execution and history

- **Steer and Stop.** After a steer, the runner refreshes `turn_seq` so Stop targets the current turn. A timeout on a reused thread no longer leaves stale `_isolated` state.
- **Scheduling.** In `divide` mode, tasks run in dependency order on a directed acyclic graph (DAG). An MCP `work(update)` also updates the epoch on `turn.task` so later events match the right task.
- **Seat changes.** Switching to `read_only` refreshes the working directory, Diff and `made_paths` rather than carrying over the previous worktree's outputs.
- **Visibility.** Paused rooms stay visible in the list. Lightweight `room.updated` SSE notifications signal changes; `GET /api/rooms/{id}/chronicle` pages through recorded events, up to 200 per page.

#### Hub, approvals and Mesh

- **Concurrent decisions.** The Hub narrows lock scopes around dispatch and notifications. The inbox, thread and external approval paths share a claim: a competing response gets `409 approval_in_progress`, not a success receipt. A forbidden response (`403`) through either approval entry point leaves the item `pending` with its original handler. Timeouts never grant permission.
- **LAN policy.** Configure `hub.require_encryption` and `hub.lan_pair_cidrs` through `/api/setup/lan-security`. Restrict pairing to trusted networks: the initial HTTP exchange precedes body encryption. See [Mesh negotiation](docs/architecture.md#aead-v2-message-body-encryption).
- **Optional crypto.** `hyperade crypto status` checks the private virtual environment used by the launcher. Only `hyperade crypto enable` installs `cryptography>=42,<45` there for Web Push and Mesh AEAD v2. The core keeps `dependencies = []`.
- **Extensions.** `extensions.updated` SSE now carries `{reason, version}` for cache refresh. The Hub checks configuration revisions and service origins before reusing credentials, and isolates damaged trust records. The extension CLI uses the configured Hub listener for reloads.

#### Storage, Automation and platform fixes

- **StateStore.** Hardened the v6 migration and FTS5 index recovery, including damaged shadow tables. The current schema remains v15. `status_counts(limit=200)` now bounds the number of recent visible tasks counted; node counts still cover the mesh.
- **Automations.** Validation identifies the offending `target.*` field. Only explicit `inject_memory` opt-in adds redacted local `SOUL.md` and `MEMORY.md` (16 KiB combined). Runs check for completion before timing out, and one malformed secret file no longer blocks unrelated rules.
- **Startup and adapters.** Diagnostics distinguish missing executables, timeouts and nonzero exits. POSIX startup checks executable permissions and symlink targets while preserving path identity. The CLI preserves Codex failures and redacts paths in options. Fixed Claude Code, Pi and terminal cleanup. The Hub rejects writes over 1 MiB before replacing `nodes.json`.
- **Drop, SSH and workers.** Drop v2 checks the committed prefix for resume. MCP accepts the nine-key `/drop/status` response with optional `prefix_sha256` as well as older responses. SSH cleanup accounts for live sessions and search indexes retain their owner. Temporary workers enforce lifetime and compute-only restrictions.
- **Git.** Checkpoints preserve HEAD history across deduplication. Diff and restore checks account for renamed paths and submodules, and discard undo rejects stale state after unstaging. Forced worktree removal is restricted to the local desktop owner.

#### Desktop and Web UI

- **Windows Lite.** Standard and Commercial ZIPs must each be `< 3.00 MiB` (3,145,728 bytes). The extracted size limit remains `< 6 MiB`.
- **First run.** Improved onboarding, pairing, startup recovery, reconnect and authentication refresh. The command palette navigates all five views. Initial JS + CSS must stay below 60 KiB gzipped (61,440 bytes).
- **Commander upgrades.** Improved Inbox, Diff history, Search and Digest. If approval fails, the UI rolls back its optimistic update without overwriting newer detail. BYO speech transcription and slash templates are accessible from the composer; Drop and SSH actions have clearer confirmations.
- **Rooms.** Rebind a seat (`rebind`), start it afresh (`afresh`) or stop just that seat. Chronicle shows recorded events rather than inferring history from the current view.
- **Setup and compute.** The Windows firewall card reports read-only diagnostics. WSL shows running distributions without starting stopped ones. Colab remote `exec` requires both scope and worker opt-in. Switch demo mode without restarting the Hub.
- **Task outputs, Automations and pairing.** `MadeArtifactsDrawer` lists registered `made` outputs. The `inject_memory` switch lets you opt in per automation. In `PairModal`, the local owner can configure LAN encryption and allowed pairing CIDRs.

#### Official modules

- **`model-gateway`** streams OpenAI-compatible chat responses over SSE and accepts an OpenAI-style Bearer forwarding key on `/v1`. Forwarding stays opt-in.
- **`bot-bridge`** handles Feishu `url_verification`, adds opt-in outbound replies for two-way Telegram and Feishu conversations, and supports windowed `/status` queries. See [module installation](modules/README.md#installing-scaffolding--local-testing) for network warning review.
- **`info-feed`** adds multiline URL editing and limited redirects. **`openai-compute`** keeps one Fleet card and removes the duplicate topology card. **`issue-tracker`** supports Jira email plus token and Windows `gh.cmd`. **`api-connector`** preserves configured paths when editing redacted settings.

## [1.0.0] — 2026-12-20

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
