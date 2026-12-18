<h1 align="center">HyperADE</h1>

<p align="center">
  <strong>Local-first war room and multi-device command deck for your existing AI coding CLIs.</strong><br/>
  Orchestrate Claude Code, Codex, Gemini CLI, and custom ACP agents across Windows, macOS, Linux, and mobile PWA — with zero telemetry, zero Docker, and zero Electron.
</p>

<p align="center">
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-MIT_%2B_100%25_MIT_Commercial-0f766e" alt="MIT License" /></a>
  <a href="#zero-telemetry--local-first-zdr"><img src="https://img.shields.io/badge/Zero_Telemetry-Local--First_ZDR-0f766e" alt="Zero Telemetry / Local-First ZDR" /></a>
  <a href="pyproject.toml"><img src="https://img.shields.io/badge/Python-3.10%2B_stdlib_(0_deps)-3776ab" alt="Python 3.10+ stdlib (0 deps)" /></a>
  <a href="docs/architecture.md"><img src="https://img.shields.io/badge/Zero-Docker_%26_Electron-0f766e" alt="Zero Docker & Electron" /></a>
  <a href="docs/packaging.md"><img src="https://img.shields.io/badge/Platform-Windows_%7C_macOS_%7C_Linux-334155" alt="Windows | macOS | Linux" /></a>
  <a href="https://github.com/M47E1/HyperADE/releases/latest"><img src="https://img.shields.io/badge/Release-v0.5.0-2563eb" alt="Release v0.5.0" /></a>
</p>

<p align="center">
  <em>MIT source code; default personal bundle includes optional CC BY-NC-SA 4.0 companion sprites (1-click toggle off); <code>-commercial</code> release is 100% MIT.</em>
</p>

<p align="center">
  <strong>English</strong> · <a href="README.zh-CN.md">简体中文</a> · <a href="#30-second-quickstart">Quickstart</a> · <a href="docs/packaging.md">Install &amp; Packaging</a> · <a href="docs/mobile-guide.md">Mobile Setup</a> · <a href="docs/architecture.md">Architecture</a> · <a href="docs/adapter-guide.md">Build an Adapter</a> · <a href="THIRD_PARTY_NOTICES.md">Notices &amp; Credits</a>
</p>

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/hero-dark.png" />
    <source media="(prefers-color-scheme: light)" srcset="docs/hero-light.png" />
    <img src="docs/hero-light.png" alt="HyperADE v0.5.0 Topology War Room on desktop and mobile PWA" width="100%" />
  </picture>
</p>
<p align="center">
  <sub><strong>Topology War Room</strong> — Auto-discover Tailscale nodes, monitor active CLI agents across Windows/Linux/macOS, stream up to 100 GiB files via Drop v2, and stay connected from mobile PWA. Switch EN/ZH or toggle minimal sprite-free UI in one click from the top bar.</sub>
</p>

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/hero-commander-dark.png" />
    <source media="(prefers-color-scheme: light)" srcset="docs/hero-commander-light.png" />
    <img src="docs/hero-commander-light.png" alt="HyperADE v0.5.0 Commander Workbench with read-only Git Diff and high-risk command approval" width="100%" />
  </picture>
</p>
<p align="center">
  <sub><strong>Commander Workbench</strong> — Steer live multi-machine sessions with per-session write leases, inspect read-only Git diffs, and gate high-risk shell commands with mandatory manual approval.</sub>
</p>

---

## Why HyperADE?

- **Zero product telemetry, no HyperADE cloud:** Run locally and pair your own devices over Tailscale. No analytics SDK, cloud relay, or cloud retention.
- **One control plane for desktop and phone:** Follow multi-machine sessions, review read-only Git diffs, approve high-risk commands, and steer supported CLIs such as Codex, Claude Code, and Antigravity (`agy-acp`).
- **Private mesh and 100 GiB Drop v2:** 1-RTT Ed25519 + X25519 pairing over Tailscale; chunked streaming transfers with resume, atomic non-overwriting writes, sandboxed HTML/image previews, and Drop → Commander media handoff.
- **Zero-dependency native footprint:** Pure Python 3.10+ stdlib (`python -S`, 0 required pip packages), `< 60 KiB` gzip Web UI, and a `148.5 KiB` Windows WPF/WebView2 shell — no Electron, no Docker.

### How HyperADE compares

| Dimension | HyperADE (`v0.5.0`) | Orca (`stablyai/orca`) | T3 Code (`pingdotgg/t3code`) | OpenHands (`All-Hands-AI/OpenHands`) |
| :--- | :--- | :--- | :--- | :--- |
| **Runtime & Footprint** | Pure Python 3.10+ stdlib (`0` pip deps) + `< 60 KiB` gzip Web UI + `148.5 KiB` Win WPF/WebView2 shell; zero Electron, zero Docker | Electron desktop app with embedded terminal PTY and browser preview | Electron desktop app backed by local server and shared Web UI | Docker sandbox microservice runtime + Web GUI (Agent Canvas) & K8s/cloud support |
| **Multi-Machine & Mobile** | Symmetric Hub + Node Agent over Tailscale (6-digit pairing, Ed25519/X25519 + HMAC-SHA256) + mobile PWA (Tailscale or Cloudflare Access) | SSH worktrees to remote hosts + native iOS/Android companion apps | T3 Connect (Cloudflare tunnel), LAN, Tailscale HTTPS, SSH + Web/mobile clients | Web-first multi-machine control plane (Docker/K8s/VPC; no standalone native mobile app) |
| **Agent Integration** | Non-invasive local CLI adapters (Codex, Claude Code, `agy-acp`, Universal ACP presets, Pi RPC, DSH, custom ACP); never reads/writes CLI auth files | Wraps existing local CLIs (Claude Code, Codex, Gemini, etc.) in parallel isolated Git worktrees | Wraps existing local CLIs with mid-thread agent switching | Built-in CodeActAgent + LiteLLM runtime; also connects external CLIs via ACP |
| **Telemetry & Privacy** | Strict zero telemetry and local-first ZDR; no analytics SDKs or cloud relay | Collects anonymous usage analytics | Product telemetry enabled by default (PostHog/Axiom; opt-out via env var `DO_NOT_TRACK=1`) | Self-hostable / enterprise VPC capable with OpenTelemetry export |
| **Large-File Transfer** | Built-in **Drop v2** chunked private-mesh streaming up to `100 GiB` (resumable, atomic write, sandboxed preview, Commander handoff) | Local filesystem / SSH worktrees (no standalone large-file transfer engine) | Files stay on host machine (no standalone large-file transfer protocol) | Files managed inside Docker sandbox container or mounted volumes |
| **License & Distribution** | 1-line installers (`install.sh` / `install.ps1`), Windows/macOS/Linux prebuilt bundles; MIT source + 100% MIT `-commercial` release (optional CC BY-NC-SA 4.0 sprites 1-click off) | MIT open source + commercial Enterprise edition | MIT open source | MIT core + commercial Cloud/Enterprise tiers |

## Zero Telemetry & Local-First ZDR

- **No product analytics or telemetry SDKs.** The Hub, Node Agent, and WebView2 shell do not phone home or track usage in the background. The Python 3.10+ backend runs on the standard library (`python -S`, zero required pip packages); the audited Web UI landing bundles are **under 60 KiB gzip**.
- **CLI interfaces, not host credentials or private stores.** HyperADE drives local CLIs through supported interfaces (`codex`, `claude`, ACP, Pi RPC, `dsh`). HyperADE never reads or writes `~/.claude.json`, `~/.codex/auth.json`, or `state_*.sqlite*`. The [Artifact Sandbox](docs/architecture.md#artifact-sandbox-grant-a-file-never-a-directory) also blocks sensitive paths including `state_5.sqlite*`, `.env` and `.env.*`, `.key`/`.pem`/`.pfx` files, `.ssh`, and `nodes.json`.
- **Narrow read-only exceptions.** The `ZI_LEGACY_READONLY_HOME` allowlist in [`scripts/audit_compliance.py`](scripts/audit_compliance.py) covers `.claude/local` for CLI discovery (bypass with `cli_path`), `.claude/projects` for session projection (override with `projects_dir=`), and `.codex/.codex-global-state.json` for workspace projection (use `CODEX_HOME` or `codex_home=` to select a different home). These exceptions do not allow writes or access to the forbidden files above.
- **No HyperADE cloud relay or retention.** The Hub binds to `127.0.0.1:18089` by default. Paired nodes communicate over your Tailscale network using a 1-RTT Ed25519 + X25519 handshake and directional HMAC-SHA256. Drop v2 streams between your devices without cloud storage. Pairing keys, configuration, and received files stay on your devices (`--data-dir` by default). The Hub stores tasks, quick clips and bounded SSE replay in [local state.db](packages/state-store/README.md).
- **Your CLI, your provider.** HyperADE does not collect, retain, or upload product telemetry. Model calls go from your local CLI to your chosen provider under your account and that provider's ZDR policy. Optional integrations you configure are separate from this guarantee.

## What this MIT open-core repository ships (v0.5.0)

The open-core repository includes **19 Python packages** (`dependencies = []`) plus `web-ui` and `desktop-shell-win`. It ships the symmetric hub and node runtime, Windows WebView2 shell, chamfered War-Room web UI (dark/light/geek presets, **1-click top-bar EN/ZH toggle**, **1-click top-bar minimal sprite-free toggle**, plus per-theme local wallpapers and node icons), **Extension API v1** (6 UI slot kinds mounted by `ExtensionHost`, plus bounded node telemetry), agent adapters, Tailscale pairing and mesh authentication (with unauthenticated `/node/v1/health` separated from authenticated `/node/v1/status`), **Drop v2** chunked streaming inbox with sandboxed previews and **Drop → Commander media handoff**, **read-only Git Diff**, **fail-closed high-risk command approval**, **7-channel notifications** (Feishu, DingTalk, WeCom, Telegram, Bark, ntfy, Webhook), **mobile QR onboarding**, and optional Cloudflare Access JWT validation. Private GPU schedulers, customer-service takeover workflows, personal briefing feeds, CNG-backed device identity, and private mobile gateway deployments plug in externally via `--ext-dir`.

Use the bundled UI to follow sessions, inspect read-only Git diffs, steer or stop supported runs, and handle approvals. Model and reasoning settings depend on the adapter; project creation and chat attachments are available. Per-thread write leases protect against conflicting writes.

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

Prebuilt releases include `web-dist/` — **no Node.js and no `pip install` required**. Append `--commercial` (macOS/Linux) or `-Commercial` (Windows) for the **100% MIT** sprite-free release. The one-line installers automatically verify the downloaded archive against `SHA256SUMS.txt` before extracting it. For manual downloads, compare the file's SHA-256 hash with its entry in `SHA256SUMS.txt` (see [the verification instructions](docs/packaging.md#check-the-download-before-extracting-or-running-it)).

### Option 1 — macOS / Linux one-line portable install (no Node.js)

Requires Python 3.10+ and a POSIX shell. Installs to `~/.local/share/hyperade/current` and creates `~/.local/bin/hyperade` without modifying your shell profile or `PATH`:

```sh
# Standard personal bundle (optional sprites, 1-click toggle off in top bar)
installer=$(curl -fsSL https://raw.githubusercontent.com/M47E1/HyperADE/main/scripts/install.sh) && sh -c "$installer" --

# 100% MIT commercial bundle (sprites stripped and disabled)
installer=$(curl -fsSL https://raw.githubusercontent.com/M47E1/HyperADE/main/scripts/install.sh) && sh -c "$installer" -- --commercial

# Launch (or run hyperade up if ~/.local/bin is on PATH)
~/.local/bin/hyperade up --open
```

*Flags: `--standard`, `--commercial`, `--version <tag>`.*

### Option 2 — Windows one-line install or manual download

Install via PowerShell to `%LOCALAPPDATA%\HyperADE\app` (a fresh install defaults to standard Lite; `-Edition full` selects the bundle that includes Python and .NET 8). Both Windows editions use WebView2 Evergreen.

```powershell
# Standard Lite (uses existing Python 3.10+ and .NET 8 Desktop Runtime x64)
& ([scriptblock]::Create((Invoke-WebRequest -UseBasicParsing 'https://raw.githubusercontent.com/M47E1/HyperADE/main/scripts/install.ps1').Content))

# Self-contained Full + 100% MIT commercial build (no Python, .NET, or Node.js required)
& ([scriptblock]::Create((Invoke-WebRequest -UseBasicParsing 'https://raw.githubusercontent.com/M47E1/HyperADE/main/scripts/install.ps1').Content)) -Edition full -Commercial
```

*Flags: `-Edition full|lite`, `-Commercial`, `-Commercial:$false`, `-Version <tag>`, `-InstallDir <path>`, `-SkipShortcut`.*

Prefer manual download? [GitHub Releases](https://github.com/M47E1/HyperADE/releases/latest) lists eight packages:

- **Windows Full and Lite Setup EXE (2):** Standard only. Run the installer directly; there is no `-commercial` Setup EXE.
- **Windows Full and Lite portable ZIP (4):** Both come in standard and `-commercial` (100% MIT) editions. Unzip the archive and run `HyperADEShell.exe`.
- **macOS/Linux portable `.tar.gz` (2):** Standard and `-commercial` (100% MIT). See Option 1 and [the packaging guide](docs/packaging.md).

- **Auto-detect local CLIs:** HyperADE scans `PATH` and common install locations and probes real protocol handshakes; rescan anytime without restarting the Hub.
- **Pair two computers without a terminal:** Connect both to the same tailnet and use the 6-digit pairing dialog in **Topology** (one code pairs both ways between compatible Hubs).
- **Connect your phone:** Open **Local Setup** (`#theme`) → **Mobile QR Onboarding** (Cloudflare Tunnel + Access recommended for Wi-Fi/5G without replacing your phone's VPN, or Tailscale-only).

### Option 3 — From source (Windows, macOS, Linux)

With Python 3.10+ and Node.js, build the UI once:

```sh
cd packages/web-ui
npm install
npm run build   # Use npm run build:commercial for the 100% MIT sprite-free build
cd ../..
python3 scripts/hyperade.py up --open
```

To build and launch in one command, run `python3 scripts/hyperade.py --build-ui up --open` (use `python` on Windows if needed; run `python3 scripts/hyperade.py doctor` for a preflight check). Hub data defaults to `%LOCALAPPDATA%\HyperADE\hub-data` on Windows and `$XDG_STATE_HOME/hyperade/hub-data` (or `~/.local/state/hyperade/hub-data`) elsewhere.

### Option 4 — Optional AI agent setup

<details>
<summary>Copy a setup prompt for Codex, Claude Code, or Antigravity</summary>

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
2. On the remote machine, open the pairing dialog, select **被连接 · 生成配对码**, and enable Node sharing. For a headless installation, run `tailscale ip -4` and use the reported address instead of the example `100.64.0.2`:

   ```sh
   python -B scripts/hyperade.py node --host 100.64.0.2 --node-id workbench --name Workbench --data-dir ./data-node --drop-dir ./received --print-pair-code
   ```

3. In the Hub's **Topology** view (`多机拓扑图`), open **Tailscale 发现与配对** from the center Patch Bay, pick the peer, click **输入配对码**, and enter the 6-digit code (including any leading zero) within **60 seconds** (single-use, locks out after 5 failures, defaults to port `18090`). Leave **双向互控** checked to pair in both directions with one code when supported. For a headless node without a peer Hub, use one-way pairing.
4. Confirm the peer's Ed25519 public key out of band. Both Hub (`identity/`) and Node Agent (`node.key`, protected by Windows DACL or POSIX `0600`) persist their identities across restarts automatically.
5. To end a pairing, use **Revoke & Unpair** (`解除配对`). The Hub always removes its local pairing on success; if the peer is unreachable, remote revocation is not confirmed.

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

## Bundled adapters & verification

| Verification tier | Adapters |
| --- | --- |
| Live-tested | Codex (`codex`), Claude Code (`claude-code`), Antigravity (`agy-acp`) |
| Protocol-tested & contract-verified (not installed locally on 2026-12-19) | OpenCode (`opencode`), Gemini CLI (`gemini-cli`), Pi RPC (`pi-rpc`), DeepSeek Harness (`dsh`) |
| Experimental ACP presets | Kimi Code (`kimi-code`), Qwen Code (`qwen-code`), Goose (`goose`), Augment Code (`auggie`), Cline (`cline`), GitHub Copilot (`copilot`) |

Experimental presets are not live-tested. For custom ACP (`HYPERADE_ACP_CUSTOM`), verify the CLI's capabilities before use.

The [adapter guide](docs/adapter-guide.md) covers built-in presets, custom ACP configuration and capability gating. HyperADE targets **trusted personal / single-operator machines**, not public multi-tenant hosting. Agents keep their native tool permissions. Access to Desktop or GUI history does not imply control of a turn already running there. The live demo is simulated, not adapter validation.

## Verification and measurements

| Measure | Result | Baseline |
| --- | --- | --- |
| Backend verification | **19 stdlib test suites** (`python -S`); Python 3.10+ runtime has **0 required pip packages** | Historical (`01f76bc`) |
| Web UI unit tests | **77/77 passed** | Historical (`01f76bc`) |
| Web UI bundle (gzip) | **41.55 KiB** entry JS + CSS · **52.79 KiB** default route · **58.79 KiB** mobile topology · **58.46 KiB** desktop cloud (all `< 60 KiB`) | Historical (`01f76bc`) |
| Windows desktop package | **2.95 MiB** portable bundle, excluding system runtimes; `HyperADEShell.exe` **148.5 KiB** | Historical (`184a09c`) |
| Mesh control-plane handshake | **13.56 ms** for a forward-secret 1-RTT Ed25519 + X25519 exchange | Historical (`184a09c`) |
| Mesh data-plane auth | **15.5 µs/op** with stdlib HMAC-SHA256; microbenchmark, not end-to-end latency | Historical (`184a09c`) |
| Drop v2 streaming | **2,409 MiB/s** on a local 64 MiB test | Historical (`184a09c`) |

## License & artwork notice

- **Source code:** [MIT License](LICENSE).
- **Optional companion sprites (`packages/web-ui/public/theme/sprites/`):** Enabled by default in standard non-commercial builds (1-click toggle off in the top bar or Appearance settings) and **excluded from MIT**. Derived from [`lmy414/ai-chan-sheets`](https://github.com/lmy414/ai-chan-sheets) ([CC BY-NC-SA 4.0](https://creativecommons.org/licenses/by-nc-sa/4.0/)) and original character art by **ZipZipPipe（胖次狐）** / **上善无形** — **non-commercial use only**. For commercial redistribution under MIT, build with `npm run build:commercial` or `scripts/package-win.ps1 -Commercial`, which strips all sprites and disables built-in sprite loading. See [`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md) and [`packages/web-ui/public/theme/sprites/LICENSE.md`](packages/web-ui/public/theme/sprites/LICENSE.md) for full attribution.
