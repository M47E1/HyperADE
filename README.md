<h1 align="center">HyperADE</h1>

<p align="center">
  <strong>Local-first war room and multi-device command deck for your existing AI coding CLIs.</strong><br/>
  Orchestrate Claude Code, Codex, Gemini CLI, and custom ACP agents across Windows, macOS, Linux, and mobile PWA — with zero telemetry, zero Docker, and zero Electron.
</p>

<p align="center">
  <a href="LICENSE"><img src="https://img.shields.io/badge/Source-MIT-0f766e" alt="MIT source code" /></a>
  <a href="#zero-telemetry--local-first-zdr"><img src="https://img.shields.io/badge/Zero_Telemetry-Local--First_ZDR-0f766e" alt="Zero Telemetry / Local-First ZDR" /></a>
  <a href="pyproject.toml"><img src="https://img.shields.io/badge/Python-3.10%2B_stdlib_(0_deps)-3776ab" alt="Python 3.10+ stdlib (0 deps)" /></a>
  <a href="docs/architecture.md"><img src="https://img.shields.io/badge/Zero-Docker_%26_Electron-0f766e" alt="Zero Docker & Electron" /></a>
  <a href="docs/packaging.md"><img src="https://img.shields.io/badge/Platform-Windows_%7C_macOS_%7C_Linux-334155" alt="Windows | macOS | Linux" /></a>
  <a href="CHANGELOG.md#140--2026-12-22"><img src="https://img.shields.io/badge/Release-v1.4.0-2563eb" alt="v1.4.0 (2026-12-22)" /></a>
</p>

<p align="center">
  <em>MIT-licensed source; the <code>-commercial</code> build excludes non-commercial portraits and retains third-party notices.</em>
</p>

<p align="center">
  <strong>English</strong> · <a href="README.zh-CN.md">简体中文</a> · <a href="#30-second-quickstart">Quickstart</a> · <a href="docs/packaging.md">Install &amp; Packaging</a> · <a href="docs/mobile-guide.md">Mobile Setup</a> · <a href="docs/architecture.md">Architecture</a> · <a href="docs/adapter-guide.md">Build an Adapter</a> · <a href="THIRD_PARTY_NOTICES.md">Notices &amp; Credits</a>
</p>

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/hero-dark.png" />
    <source media="(prefers-color-scheme: light)" srcset="docs/hero-light.png" />
    <img src="docs/hero-light.png" alt="HyperADE Topology War Room on desktop and mobile PWA" width="100%" />
  </picture>
</p>
<p align="center">
  <sub><strong>Topology War Room</strong> — Auto-discover Tailscale nodes, monitor active CLI agents across Windows/Linux/macOS, stream up to 100 GiB files via Drop v2, and stay connected from mobile PWA. Switch EN/ZH or toggle minimal sprite-free UI in one click from the top bar.</sub>
</p>

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/hero-commander-dark.png" />
    <source media="(prefers-color-scheme: light)" srcset="docs/hero-commander-light.png" />
    <img src="docs/hero-commander-light.png" alt="HyperADE Commander Workbench with Git Diff and a command approval prompt" width="100%" />
  </picture>
</p>
<p align="center">
  <sub><strong>Commander Workbench</strong> — Review Git diffs, sandboxed artifact previews, Second Look and interactive Codex approvals on the local desktop.</sub>
</p>

---

## Why HyperADE?

- **Zero product telemetry, no HyperADE cloud:** Run locally and pair your own devices over Tailscale. No analytics SDK, cloud relay, or cloud retention.
- **One control plane for desktop and phone:** Follow sessions, review changes and handle approvals that the CLI exposes. High-risk requests never pass on timeout. Git write actions require the local desktop owner.
- **Private mesh and 100 GiB Drop v2:** 1-RTT Ed25519 + X25519 pairing over Tailscale; chunked streaming transfers with resume, atomic non-overwriting writes, sandboxed HTML/image previews, and Drop → Commander media handoff.
- **Lightweight runtime:** Python 3.10+ core (`dependencies = []`) and a Windows WPF/WebView2 shell. The Windows Lite ZIP must be `< 3.00 MiB`, excluding system runtimes. By default, Lite runs with `-I -S -B` and no third-party Python packages.
- **[Optional crypto](docs/architecture.md#aead-v2-message-body-encryption):** For Web Push or LAN AEAD v2, run `hyperade crypto enable` to install `cryptography>=42,<45` in a private virtual environment. Check it with `hyperade crypto status`. In v1.4.0, `HyperADEShell.exe`, the `install.sh` and Homebrew launchers, `hyperade up` and `hyperade hub` use the verified environment with `-I -B`. For v1.0.0 builds, follow the [source installation instructions](docs/packaging.md#optional-crypto).

### How HyperADE compares

| Dimension | HyperADE | Orca (`stablyai/orca`) | T3 Code (`pingdotgg/t3code`) | OpenHands (`All-Hands-AI/OpenHands`) |
| :--- | :--- | :--- | :--- | :--- |
| **Runtime & Footprint** | Python 3.10+ stdlib, Web UI and optional WPF/WebView2 shell; no Electron or Docker | Electron desktop app with embedded terminal PTY and browser preview | Electron desktop app backed by local server and shared Web UI | Docker sandbox microservice runtime + Web GUI (Agent Canvas) & K8s/cloud support |
| **Multi-Machine & Mobile** | Symmetric Hub + Node Agent over Tailscale (6-digit pairing, Ed25519/X25519 + HMAC-SHA256) + mobile PWA (Tailscale or Cloudflare Access) | SSH worktrees to remote hosts + native iOS/Android companion apps | T3 Connect (Cloudflare tunnel), LAN, Tailscale HTTPS, SSH + Web/mobile clients | Web-first multi-machine control plane (Docker/K8s/VPC; no standalone native mobile app) |
| **Agent Integration** | Non-invasive local CLI adapters (Codex, Claude Code, `agy-acp`, Universal ACP presets, Pi RPC, DSH, custom ACP); never reads/writes CLI auth files | Wraps existing local CLIs (Claude Code, Codex, Gemini, etc.) in parallel isolated Git worktrees | Wraps existing local CLIs with mid-thread agent switching | Built-in CodeActAgent + LiteLLM runtime; also connects external CLIs via ACP |
| **Telemetry & Privacy** | Strict zero telemetry and local-first ZDR; no analytics SDKs or cloud relay | Collects anonymous usage analytics | Product telemetry enabled by default (PostHog/Axiom; opt-out via env var `DO_NOT_TRACK=1`) | Self-hostable / enterprise VPC capable with OpenTelemetry export |
| **Large-File Transfer** | Built-in **Drop v2** chunked private-mesh streaming up to `100 GiB` (resumable, atomic write, sandboxed preview, Commander handoff) | Local filesystem / SSH worktrees (no standalone large-file transfer engine) | Files stay on host machine (no standalone large-file transfer protocol) | Files managed inside Docker sandbox container or mounted volumes |
| **License & Distribution** | MIT-licensed source; the `-commercial` build excludes non-commercial portraits and retains third-party notices | MIT open source + commercial Enterprise edition | MIT open source | MIT core + commercial Cloud/Enterprise tiers |

## Zero Telemetry & Local-First ZDR

- **No product analytics or telemetry SDKs.** The Hub, Node Agent, and WebView2 shell do not phone home or track usage in the background.
- **CLI interfaces, not host credentials or private stores.** HyperADE uses supported interfaces (`codex`, `claude`, ACP, Pi RPC, `dsh`). It leaves CLI configuration unchanged and never accesses CLI credentials or private state databases. The [Artifact Sandbox](docs/architecture.md#artifact-sandbox-grant-a-file-never-a-directory) also blocks sensitive paths including `state_5.sqlite*`, `.env` and `.env.*`, `.key`/`.pem`/`.pfx` files, `.ssh`, and `nodes.json`.
- **Narrow read-only exceptions.** The [audit allowlist](scripts/audit_compliance.py) covers Claude Code discovery (override with `cli_path`), Claude Code session projection (`projects_dir=`) and Codex workspace projection (`CODEX_HOME` or `codex_home=`). None permits writes or access to credentials.
- **No HyperADE cloud relay or retention.** The Hub binds to `127.0.0.1:18089` by default. Paired nodes communicate over your Tailscale network using a 1-RTT Ed25519 + X25519 handshake and directional HMAC-SHA256. Drop v2 streams between your devices without cloud storage. Pairing keys, configuration, and received files stay on your devices (`--data-dir` by default). The Hub stores tasks, quick clips and bounded SSE replay in [local state.db](packages/state-store/README.md).
- **Your CLI, your provider.** HyperADE does not collect, retain, or upload product telemetry. Model calls go from your local CLI to your chosen provider under your account and that provider's ZDR policy. Optional integrations are separate: BYO STT sends audio to your chosen endpoint and Web Push uses your browser's push service.

## Capability matrix

The table groups features by development milestone, not release tag. [v1.4.0](CHANGELOG.md#140--2026-12-22) (2026-12-22, **Project Clarity**) upgrades SQLite schema to v18 (adding `automation_runs.digest_json` on top of v17) and adds Agent-Ready zero-manual setup, 429 dual-track relay/fallback, three-part Morning Brief, and plain-language UI decluttering. Only English (`en`) and Simplified Chinese (`zh-CN`) are maintained.

| Version | Workflow | What you can do and where it stops |
| --- | --- | --- |
| v0.6.0 | Commander & writable Git Diff | Search threads, export redacted Markdown/HTML, inspect checkpoints and work in isolated Git worktrees. Stage, unstage, discard/undo, commit, merge, push and open PRs from the primary loopback desktop, not mobile or a tunnel. |
| v0.6.0 | Handoff, Split View & Fan-out | Preview a redacted task and optional patch before handing it to another agent. `patch_sha256` is an integrity check, not proof of origin. Compare 2–3 desktop panes or explicitly run one prompt on 2–3 targets in separate worktrees; each run consumes quota. |
| v0.6.0 | [Extensions v1.2](docs/extension-agent-guide.md) | Six UI slot types, configuration, hot reload and context providers. Install [optional modules](modules/README.md) on demand, e.g. `hyperade ext install local-rag`. Review the scan and directory hash before running `hyperade ext enable local-rag --accept-warnings` for `@rag`. |
| v0.6.0 | SSH & temporary compute | Connect via OpenSSH with a verified host key and remote Python 3.10+, or invite a Colab / RunPod worker. Quick Tunnel is optional; command execution requires opt-in. |
| v0.6.0 | [Built-in MCP Server](packages/mcp-server/README.md) | `hyperade mcp` uses stdio by default; authenticated loopback HTTP is optional. List nodes/tasks, prepare or apply a Handoff, send a Drop or request approval. Worker spawning is off by default. |
| v0.6.0 | Bidirectional Drop v2 | Resume uploads and download time-limited Outbox shares. `64 KiB` is the Drop engine's read/write buffer, **not** an end-to-end Hub memory limit. |
| v0.6.1 | Inbox · Waiting for your decision | Review adapter approvals, questions and external MCP approval requests together. Filtered requests cannot be approved or answered. Disconnected MCP requests are cancelled, not revived after restart. |
| v0.6.1 | Single-chat Second Look | Ask another agent to review the latest completed reply, optionally with a diff. Confirm cross-node or permission-bypass targets and separately confirm suspected sensitive diff content. Check the read-only tier below. |
| v0.6.1 | Three-part task digest & `made` | See progress, stalled tasks and pending decisions. The local `made` API lists only allowlisted outputs (up to 12 per task, 2 MiB each). Downloads recheck SHA-256. |
| v0.6.1 | Setup & SSH/WSL hardening | Distinguish a missing CLI from a timeout or nonzero exit. The read-only Windows firewall probe needs no elevation and does not prove reachability. SSH pins the remote interpreter and restricts `.pyz` rollback. WSL discovery lists running distributions without starting stopped VMs. |
| v0.7.0 | Commander input | `CommanderView` already supports drag-and-drop uploads and pasting images. Use `@file` for workspace path suggestions, expand slash templates such as `/review`, or dictate with your own speech-to-text endpoint (BYO STT). |
| v0.7.0 | PWA & local terminal | RFC 8291 Web Push requires optional crypto on the Hub and browser permission in a secure context. The terminal loads on demand: Windows ConPTY or POSIX PTY, primary loopback desktop owner only, never from the phone or a tunnel. |
| v0.7.0 | Desktop entry & modules | Windows Full/Lite installers; macOS and Linux desktop shortcuts open the browser. `quota-panel` and `bot-bridge` join the five original optional modules. |
| v0.8.0 | Multi-agent rooms | A separate ledger tracks seats, tasks, messages and live output. Permission checks and a turn limit keep unattended work bounded. |
| v0.8.0 | Room workflows | Non-read-only seats in Git repositories use separate worktrees. Read-only seats and eligible local non-Git workspaces may use the original workspace. Use `divide` for implementation and review. In `independent`, ask without an `@` mention to collect blind answers before synthesis. |
| v0.8.0 | [Room MCP](docs/architecture.md#room-mcp) | The Hub limits questions and detects wait cycles. All five stdio-only tools return objects in `structuredContent`; peers returns `{"peers": [...]}`. In v1.2.0, `claude-code` and `codex` use temporary per-turn `--room-only` configuration without changing user settings. |
| v0.8.0 | Automation | Run on an `interval` ≥ 60s or a `custom_v2` / `github` webhook verified with HMAC-SHA256. Explicitly opt in to inject redacted `SOUL.md` and `MEMORY.md` from the local workspace (16 KiB combined). No automatic push or merge. |
| v0.9.0 | Room map & Chronicle | Follow seat interactions on the SVG map. Chronicle groups milestones into 5m windows and folds windows that ended more than 30m ago. In v1.2.0 it reads recorded room events, up to 200 per page. |
| v0.9.0 | 11 official optional modules | `design-picker`, `issue-tracker`, `cloud-vm-recipes` and `model-gateway` bring the catalog to 11. Modules are installed separately and disabled by default. |
| v0.9.0 | LAN AEAD v2 | Pair only on a trusted LAN: the initial HTTP exchange is unencrypted. Subsequent LAN Mesh sessions require optional crypto on both ends. AEAD v2 (RFC 8439 ChaCha20-Poly1305) encrypts request and response bodies with no fallback to v1. |
| v1.4.0 | Project Clarity | Agent-Ready AI prompt & JSON auto-fill for Cloudflare, notifications and SSH; 429 frontend relay + backend automation fallback with SQLite v18 `digest_json` and `GET /api/automations/brief`; mobile three-part Morning Brief & desktop compact strip; Commander decluttering and plain-language copy. |

**Upgrading?** Stop the services and back up each **entire data directory** first. Never downgrade in place against a shared or migrated directory. Restore the matching backup to a separate location for rollback. [Upgrade Nodes before the Hub](docs/packaging.md#install-or-upgrade) in mixed deployments: older Nodes can block [Mesh negotiation](docs/architecture.md#aead-v2-message-body-encryption) by rejecting `/handshake/v2` with a status other than `404` or `405`. If you installed `bot-bridge` on v1.0.0, [upgrade or reinstall `bot-bridge 0.2.0`](CHANGELOG.md#101--2026-12-20).

**One-click Minimal mode:** In the standard build, switch from portraits to geometric badges in the top bar, next to EN/ZH. This changes the display, not which files ship.

**Away from your desk?** Use [mobile QR onboarding](docs/mobile-guide.md) with Tailscale or optional Cloudflare Access. Notifications support Feishu, DingTalk, WeCom, Telegram, Bark, ntfy and webhooks.

```mermaid
flowchart LR
    Browser["Desktop browser / mobile PWA"] --> Hub["hub-gateway: UI + API + SSE"]
    Shell["Windows WebView2 shell"] -->|"Loopback Nonce/Proof + Job Object"| Hub
    Hub -->|"In-process embedded NodeApp"| Local["Local node"]
    Hub -->|"1-RTT Ed25519/X25519 + HMAC-SHA256 over Tailscale"| Remote["Remote node-agent"]
    Local --> Agents["Codex · Claude Code · Universal ACP · Pi RPC · DSH"]
    Remote --> RemoteAgents["Remote CLI adapters"]
```

## 30-second Quickstart

Prebuilt releases include `web-dist/` — **no Node.js or `pip install` required for the core**. Append `--commercial` (macOS/Linux) or `-Commercial` (Windows) for the build without non-commercial portraits, with third-party notices retained. The one-line installers automatically verify the downloaded archive against `SHA256SUMS.txt` before extracting it. For manual downloads, compare the file's SHA-256 hash with its entry in `SHA256SUMS.txt` (see [the verification instructions](docs/packaging.md#check-the-download-before-extracting-or-running-it)).

### Option 1 — macOS / Linux one-line portable install (no Node.js)

Requires Python 3.10+ and a POSIX shell. Installs to `~/.local/share/hyperade/current` and creates `~/.local/bin/hyperade` without modifying your shell profile or `PATH`:

```sh
# Standard personal bundle (optional sprites, 1-click toggle off in top bar)
installer=$(curl -fsSL https://raw.githubusercontent.com/M47E1/HyperADE/main/scripts/install.sh) && sh -c "$installer" --

# Commercial bundle (sprites excluded, third-party notices retained)
installer=$(curl -fsSL https://raw.githubusercontent.com/M47E1/HyperADE/main/scripts/install.sh) && sh -c "$installer" -- --commercial

# Launch (or run hyperade up if ~/.local/bin is on PATH)
~/.local/bin/hyperade up --open
```

*Flags: `--standard`, `--commercial`, `--version <tag>`.*

macOS and Linux ship the **CLI + PWA**. Use `hyperade desktop install` for a Linux menu entry or macOS `.command` launcher. `hyperade up --app` opens a browser app window when available. [User services are optional](docs/packaging.md#desktop-entry-and-optional-user-service). Native desktop shells are deferred to v1.1; community contributions are welcome.

### Option 2 — Windows one-line install or manual download

Install via PowerShell to `%LOCALAPPDATA%\HyperADE\app` (a fresh install defaults to standard Lite; `-Edition full` selects the bundle that includes Python and .NET 8). Both Windows editions use WebView2 Evergreen.

```powershell
# Standard Lite (uses existing Python 3.10+ and .NET 8 Desktop Runtime x64)
& ([scriptblock]::Create((Invoke-WebRequest -UseBasicParsing 'https://raw.githubusercontent.com/M47E1/HyperADE/main/scripts/install.ps1').Content))

# Self-contained Full commercial build (no separate Python, .NET, or Node.js required)
& ([scriptblock]::Create((Invoke-WebRequest -UseBasicParsing 'https://raw.githubusercontent.com/M47E1/HyperADE/main/scripts/install.ps1').Content)) -Edition full -Commercial
```

*Flags: `-Edition full|lite`, `-Commercial`, `-Commercial:$false`, `-Version <tag>`, `-InstallDir <path>`, `-SkipShortcut`.*

For manual downloads, check the tag on [GitHub Releases](https://github.com/M47E1/HyperADE/releases/latest). The v1.4.0 build produces eight application packages, separate from the [module archives and catalog](modules/README.md):

- **Windows Full and Lite Setup EXE (2):** Standard only. Run the installer directly; there is no `-commercial` Setup EXE.
- **Windows Full and Lite portable ZIP (4):** Both come in standard and `-commercial` editions. Unzip the archive and run `HyperADEShell.exe`.
- **macOS/Linux portable `.tar.gz` (2):** Standard and `-commercial`. See Option 1 and [the packaging guide](docs/packaging.md).

- **Auto-detect local CLIs:** HyperADE scans `PATH` and common install locations and probes real protocol handshakes; rescan anytime without restarting the Hub.
- **Pair two computers without a terminal:** Connect both to the same tailnet and use the 6-digit pairing dialog in **Topology** (one code pairs both ways between compatible Hubs).
- **Connect your phone:** On the local Hub, open **Settings → General & system** (`#settings/general`) → **Connect by QR code**. Choose Cloudflare Tunnel + Access or Tailscale-only.

### Option 3 — From source (Windows, macOS, Linux)

With Python 3.10+ and Node.js, build the UI once:

```sh
cd packages/web-ui
npm install
npm run build   # Use npm run build:commercial to exclude the optional sprites
cd ../..
python3 scripts/hyperade.py up --open
```

To build and launch in one command, run `python3 scripts/hyperade.py --build-ui up --open` (use `python` on Windows if needed; run `python3 scripts/hyperade.py doctor` for a preflight check). Hub data defaults to `%LOCALAPPDATA%\HyperADE\hub-data` on Windows and `$XDG_STATE_HOME/hyperade/hub-data` (or `~/.local/state/hyperade/hub-data`) elsewhere.

### Option 4 — Optional AI agent setup

<details>
<summary>Copy a setup prompt for Codex, Claude Code, or AGY ACP</summary>

```text
I'm in a HyperADE source checkout. Run python3 scripts/hyperade.py doctor
(use python on Windows if needed). Tell me what's ready and what's missing.
If the Web UI isn't built, ask before installing build dependencies. Then
run python3 scripts/hyperade.py --build-ui up --open; use the absolute
path to the script if needed.

If I ask to pair a second machine, follow the README's Tailscale steps.
Confirm the target and network access with me, and have me verify the
peer key and enter the one-time pairing code.
If I ask for a plugin, copy examples/sample-extension/hello-warroom into
a new directory, update its manifest, and show how to test with --ext-dir.
Don't expose service ports publicly or read my CLI credentials. Report
what you actually verified and anything I still need to do.
```

</details>

## Tailscale auto-discovery + one-code mutual pairing

1. Sign both machines in to the same Tailscale tailnet and restrict TCP `18090` to **trusted operators and devices**. HyperADE's [discovery](packages/hub-gateway/hyperade_hub_gateway/tailscale.py) reads `tailscale status --json` to list tailnet peers without port-scanning.
2. On the remote machine, open **Discover & pair nodes**, select **Accept connections · Generate code**, then click **Allow pairing & generate code**. For a headless installation, run `tailscale ip -4` and use the reported address instead of the example `100.64.0.2`:

   ```sh
   python -B scripts/hyperade.py node --host 100.64.0.2 --node-id workbench --name Workbench --data-dir ./data-node --drop-dir ./received --print-pair-code
   ```

3. In the desktop Hub's top bar, choose **+ Add → Pair computers** to open **Discover & pair nodes**. In the **Cloud** view, you can also click **Discover & pair**. Pick the peer, click **Enter code**, and enter the 6-digit code (including any leading zero) within **60 seconds** (single-use, locks out after 5 failures, defaults to port `18090`). Leave **Two-way control** checked to pair in both directions with one code when supported. For a headless node without a peer Hub, use one-way pairing.
4. Confirm the peer's Ed25519 public key out of band. Both Hub (`identity/`) and Node Agent (`node.key`, protected by Windows DACL or POSIX `0600`) persist their identities across restarts automatically.
5. To end a pairing, use **Unpair**. The Hub always removes its local pairing on success; if the peer is unreachable, remote revocation is not confirmed.

From the desktop Hub, **Agent Management** can inspect real handshake status, rescan CLIs, and configure Agent paths and custom ACP on a paired node. It uses the paired mesh; it is not exposed through the mobile ingress. See [Mobile Setup](docs/mobile-guide.md) for phone access.

## Standalone zero-dependency packages

Every core building block lives in its own package and can be vendored or copied directly into other Python 3.10+ / .NET 8 projects:

| Package | What you can reuse directly |
| --- | --- |
| [`loopback-auth`](packages/loopback-auth/README.md) | Private loopback tokens (Windows DACL / POSIX `0600`), Nonce/Proof anti-hijack handshake, one-use browser tickets |
| [`mesh-auth`](packages/mesh-auth/README.md) | Pure-stdlib RFC 8032 Ed25519 + RFC 7748 X25519 1-RTT session establishment and directional HMAC-SHA256 verification |
| [`drop-v2`](packages/drop-v2/README.md) | 100 GiB chunked transfer engine, atomic no-overwrite publication, Windows NTFS junction & 8.3 short-path hardening |
| [`artifact-sandbox`](packages/artifact-sandbox/README.md) | Scoped expiring capability links, strict HTML/image sandbox CSP headers, sensitive-file denylist |
| [`desktop-shell-win`](packages/desktop-shell-win/README.md) | Framework-dependent Windows x64 WPF + WebView2 host with Job Object child reaping and system tray support |

See [docs/packaging.md](docs/packaging.md) for all eight release packages, SHA-256 verification commands (`SHA256SUMS.txt`), and offline mirror setup.

## Adapter verification and Second Look guarantees

| Verification tier | Adapters |
| --- | --- |
| Live-tested | Codex (`codex`), Claude Code (`claude-code`), AGY ACP (`agy-acp`) |
| Protocol and contract tests only | OpenCode (`opencode`), Gemini CLI (`gemini-cli`), Pi RPC (`pi-rpc`), DeepSeek Harness (`dsh`) |
| Experimental ACP presets | Kimi Code (`kimi-code`), Qwen Code (`qwen-code`), Goose (`goose`), Augment Code (`auggie`), Cline (`cline`), GitHub Copilot (`copilot`) |

Only the first tier reflects live CLI tests. Even there, capabilities vary: [Claude Code](packages/adapters/claude-code/README.md) does not expose interactive approval replies here. Verify custom ACP (`HYPERADE_ACP_CUSTOM`) separately.

**CLI name conflicts:** `goose`, `auggie`, `cline` and `copilot` are now reserved built-in IDs. Rename any custom ACP entries using them **before upgrading**. Check the resolved executable and publisher on each Node. If another program uses the same name, select the intended CLI by absolute path and rescan. See the [expected commands](docs/packaging.md#cli-name-conflicts).

| Second Look mode | What protects the workspace? |
| --- | --- |
| `enforced` | The target adapter explicitly enforces read-only execution, with permission bypass off. |
| `prompt_only` | The prompt asks for a review without edits. The target may still write files. Assume this for built-ins unless enforcement is explicitly reported. |

**[Report a live adapter test](https://github.com/M47E1/HyperADE/issues/new?template=adapter-live-test.yml)** or contribute a PR with a regression fixture. Use a disposable workspace and a real CLI. Include the adapter ID, OS, Python, CLI and HyperADE versions, connection type, reproducible steps and redacted outcomes for discovery, a turn, resume, stop and approvals where supported. Mark unsupported or untested actions. Omit credentials, private paths and raw transcripts.

The [adapter guide](docs/adapter-guide.md) covers built-in presets, custom ACP configuration and capability gating. HyperADE targets **trusted personal / single-operator machines**, not public multi-tenant hosting. Agents keep their native tool permissions. Access to Desktop or GUI history does not imply control of a turn already running there. The live demo is simulated, not adapter validation.

## Verification and measurements

The [v0.6.1 smoke checklist](docs/smoke-checklist.md) covers only part of v1.4.0. For gzipped initial Web UI JS + CSS, `scripts/audit_compliance.py --check-bundle` checks a soft target of `< 60 KiB` (61,440 B, warning only) and enforces a hard release gate of `< 75 KiB` (76,800 B). Measure the candidate with `scripts/bench_baseline.py` and record the commit and environment; earlier benchmarks do not describe this build.

## License & artwork notice

- [MIT-licensed source](LICENSE); the `-commercial` build excludes non-commercial portraits and retains [third-party notices](THIRD_PARTY_NOTICES.md). Bundled dependencies and runtimes keep their own terms.
- **Optional companion sprites:** Standard builds show them by default. They are **excluded from MIT** and for **non-commercial use only**. Derived from [`lmy414/ai-chan-sheets`](https://github.com/lmy414/ai-chan-sheets) ([CC BY-NC-SA 4.0](https://creativecommons.org/licenses/by-nc-sa/4.0/)) and original character art by **ZipZipPipe（胖次狐）** / **上善无形**. See [artwork credits](packages/web-ui/public/theme/sprites/LICENSE.md). Use `npm run build:commercial` or `scripts/package-win.ps1 -Commercial` to strip the assets and disable built-in sprite loading.
