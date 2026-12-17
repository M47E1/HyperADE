<h1 align="center">HyperADE</h1>

<p align="center">
  <strong>One local-first control plane for GPU workloads and AI agents.</strong><br/>Coordinate agents from your computer or mobile PWA, and move files up to 100 GiB across your private network.
</p>

<p align="center">
  <a href="LICENSE"><img src="https://img.shields.io/badge/MIT-License-0f766e" alt="MIT License" /></a>
  <a href="#zero-telemetry--local-first-zdr"><img src="https://img.shields.io/badge/Zero_Telemetry-Local--First_ZDR-0f766e" alt="Zero Telemetry / Local-First ZDR" /></a>
  <a href="#30-second-quickstart"><img src="https://img.shields.io/badge/Python-3.10%2B-3776ab" alt="Python 3.10+" /></a>
  <a href="docs/architecture.md"><img src="https://img.shields.io/badge/Zero-Docker-0f766e" alt="Zero Docker" /></a>
  <a href="packages/desktop-shell-win/README.md"><img src="https://img.shields.io/badge/Zero-Electron-0f766e" alt="Zero Electron" /></a>
  <a href="https://github.com/M47E1/HyperADE/releases/latest"><img src="https://img.shields.io/badge/Windows-Portable-334155" alt="Windows Portable" /></a>
</p>

<p align="center">
  <strong>English</strong> · <a href="README.zh-CN.md">简体中文</a> · <a href="#30-second-quickstart">Quickstart</a> · <a href="docs/mobile-guide.md">Mobile Setup</a> · <a href="docs/architecture.md">Architecture</a> · <a href="docs/adapter-guide.md">Build an Adapter</a> · <a href="THIRD_PARTY_NOTICES.md">Notices &amp; Credits</a>
</p>

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: light)" srcset="docs/hero-light.png" />
    <img src="docs/hero-dark.png" alt="HyperADE v0.4.1 on desktop and mobile" width="100%" />
  </picture>
</p>

---

## Why HyperADE?

- **Zero product telemetry, no HyperADE cloud:** Run locally and pair your own devices. HyperADE has no analytics collector, cloud relay, or cloud retention.
- **One control plane for desktop and phone:** Follow sessions, handle approvals, and steer supported agents such as Codex, Antigravity, and Claude Code.
- **Private mesh and 100 GiB Drop:** Pair over Tailscale; transfer files in chunks with resume while the session is active and sandboxed HTML and image previews.
- **Lightweight native UI:** Windows WebView2 and a mobile PWA, without Electron, Docker, or required pip packages. External extensions can add workflows such as GPU scheduling and human handoff.

## Zero Telemetry & Local-First ZDR

- **No product analytics or telemetry SDKs.** The Hub, Node Agent, and WebView2 shell do not phone home or track usage in the background. The Python 3.10+ backend runs on the standard library (`python -S`, zero required pip packages); the audited Web UI landing bundles are **under 60 KiB gzip**.
- **CLI interfaces, not host credentials or private stores.** HyperADE drives local CLIs through supported interfaces (`codex`, `claude`, ACP, Pi RPC, `dsh`). HyperADE never reads or writes `~/.claude.json`, `~/.codex/auth.json`, or `state_*.sqlite*`. The [Artifact Sandbox](docs/architecture.md#artifact-sandbox-grant-a-file-never-a-directory) also blocks sensitive paths including `state_5.sqlite*`, `.env` and `.env.*`, `.key`/`.pem`/`.pfx` files, `.ssh`, and `nodes.json`.
- **Narrow read-only exceptions.** The `ZI_LEGACY_READONLY_HOME` allowlist in [`scripts/audit_compliance.py`](scripts/audit_compliance.py) covers `.claude/local` for CLI discovery (bypass with `cli_path`), `.claude/projects` for session projection (override with `projects_dir=`), and `.codex/.codex-global-state.json` for workspace projection (use `CODEX_HOME` or `codex_home=` to select a different home). These exceptions do not allow writes or access to the forbidden files above.
- **No HyperADE cloud relay or retention.** The Hub binds to `127.0.0.1:18089` by default. Paired nodes communicate over your Tailscale network using a 1-RTT Ed25519 + X25519 handshake and directional HMAC-SHA256. Drop v2 streams between your devices without cloud storage. Pairing keys, configuration, and received files stay on your devices (`--data-dir` by default); SSE replay is bounded and in memory only.
- **Your CLI, your provider.** HyperADE does not collect, retain, or upload product telemetry. Model calls go from your local CLI to your chosen provider under your account and that provider's ZDR policy. Optional integrations you configure are separate from this guarantee.

## What this MIT open-core repository ships (v0.4.1)

The open-core repository includes **19 Python packages** plus `web-ui` and `desktop-shell-win`. It ships the symmetric hub and node runtime, Windows WebView2 shell, chamfered War-Room web UI (dark/light/geek presets + per-theme local wallpapers and node icons), **Extension API v1** (6 UI slot kinds mounted by `ExtensionHost`, plus bounded node telemetry), agent adapters, Tailscale pairing and mesh authentication (with unauthenticated `/node/v1/health` separated from authenticated `/node/v1/status`), **Drop v2** with sandboxed previews and **Drop → Commander media handoff**, **read-only Git Diff**, **7-channel notifications** (Feishu, DingTalk, WeCom, Telegram, Bark, ntfy, Webhook), **mobile QR onboarding**, and optional Cloudflare Access JWT validation. It does **not** ship private GPU schedulers, customer-service takeover workflows, personal briefing feeds, CNG-backed device identity, or private mobile gateway deployments — those plug in externally via `--ext-dir`.

Use the bundled UI to follow sessions, inspect read-only Git diffs, steer or stop supported runs, and handle approvals. Model and reasoning settings depend on the adapter; project creation and chat attachments are available. Per-thread write leases protect against conflicting writes. LIVE DEMO uses simulated nodes and requires no agent login.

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

### Option 1 — Windows Full ZIP (recommended)

1. Download **`HyperADE-*-win-x64-full.zip`** from [GitHub Releases](https://github.com/M47E1/HyperADE/releases/latest). Full includes Python and .NET 8: no Python, .NET, Node.js, or pip to install. If you already have Python 3.10+ and the .NET 8 Desktop Runtime x64, choose **`HyperADE-*-win-x64-lite.zip`** (under 2 MiB).
2. Unzip it and double-click `HyperADEShell.exe` to open HyperADE in real mode. Both packages use the Windows WebView2 Evergreen Runtime, normally preinstalled on up-to-date Windows.
3. Open **Local Setup** (`本机接入与系统配置`, `#theme`). Click **创建桌面快捷方式** to create a desktop shortcut. HyperADE automatically looks for supported CLIs on the PATH and in common install locations, then quietly probes their real protocol handshakes. Agent diagnostics distinguish a ready Agent from one that is missing, needs login, or failed to start. Rescan after installing or signing in without restarting the Hub.

**Pair two computers without a terminal:** connect them to the same tailnet and use the pairing dialog in **Topology**. One code pairs in both directions by default between compatible Hubs. Use **Agent Management** to select your own or a paired node and inspect, rescan, or update that node's Agent configuration.

**Connect your phone:** click **手机扫码接入** in Local Setup. [Cloudflare Tunnel + Access](docs/mobile-guide.md) is recommended for mobile on Wi-Fi or cellular without replacing your phone's VPN. The same dialog offers a Tailscale-only option for private access.

### Option 2 — From source (Windows, macOS, Linux)

With Python 3.10+ and Node.js, build the UI once:

```sh
cd packages/web-ui
npm install
npm run build
cd ../..
```

Launch the real Hub with a one-use browser ticket on the default loopback address:

```sh
python3 scripts/hyperade.py up --open
```

To build and launch in one command, run `python3 scripts/hyperade.py --build-ui up --open`.
From another working directory, pass the absolute path to `scripts/hyperade.py`.
The script finds the checkout from that path; explicitly supplied relative data or config paths still use your working directory.

Use `python` if that is the command on your `PATH`, and `python3 scripts/hyperade.py doctor` for a preflight check. Hub data defaults to `%LOCALAPPDATA%\HyperADE\hub-data` on Windows and `$XDG_STATE_HOME/hyperade/hub-data` (or `~/.local/state/hyperade/hub-data`) elsewhere. To reuse an existing source installation's data directory, pass `--data-dir` explicitly.

### Option 3 — Optional AI agent setup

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

## Bundled adapters & v0.2 verification

| Adapters | Verification tier |
| --- | --- |
| Codex, Claude Code, Antigravity (`agy-acp`) | Live-tested |
| Universal ACP presets: OpenCode, Gemini CLI | Protocol-tested and contract-verified; live CLI validation pending |
| Native Pi RPC (`pi-rpc`), generic DeepSeek Harness (`dsh`) | Protocol-tested and contract-verified; live CLI validation pending |
| Universal ACP presets: Kimi Code, Qwen Code | Experimental; live CLI validation pending |
| Custom ACP (`HYPERADE_ACP_CUSTOM`) | Bring your own ACP CLI; verify its capabilities before use |

The [adapter guide](docs/adapter-guide.md) covers built-in presets, custom ACP configuration and capability gating. HyperADE targets **trusted personal / single-operator machines**, not public multi-tenant hosting. Agents keep their native tool permissions. Access to Desktop or GUI history does not imply control of a turn already running there. The live demo is simulated, not adapter validation.

## Verification and measurements

| Measure | Result | Baseline |
| --- | --- | --- |
| Backend verification | **19 stdlib test suites** (`python -S`); Python 3.10+ runtime has **0 required pip packages** | v0.4.1 (`01f76bc`) |
| Web UI unit tests | **77/77 passed** | v0.4.1 (`01f76bc`) |
| Web UI bundle (gzip) | **41.55 KiB** entry JS + CSS · **52.79 KiB** default route · **58.79 KiB** mobile topology · **58.46 KiB** desktop cloud (all `< 60 KiB`) | v0.4.1 (`01f76bc`) |
| Windows desktop package | **2.95 MiB** portable bundle, excluding system runtimes; `HyperADEShell.exe` **148.5 KiB** | Historical (`184a09c`) |
| Mesh control-plane handshake | **13.56 ms** for a forward-secret 1-RTT Ed25519 + X25519 exchange | Historical (`184a09c`) |
| Mesh data-plane auth | **15.5 µs/op** with stdlib HMAC-SHA256; microbenchmark, not end-to-end latency | Historical (`184a09c`) |
| Drop v2 streaming | **2,409 MiB/s** on a local 64 MiB test | Historical (`184a09c`) |

## License & artwork notice

- **Source code:** [MIT License](LICENSE).
- **Optional companion sprites (`packages/web-ui/public/theme/sprites/`):** Enabled by default in standard non-commercial builds (can be toggled off in Appearance settings) and **excluded from MIT**. Derived from [`lmy414/ai-chan-sheets`](https://github.com/lmy414/ai-chan-sheets) ([CC BY-NC-SA 4.0](https://creativecommons.org/licenses/by-nc-sa/4.0/)) and original character art by **ZipZipPipe（胖次狐）** / **上善无形** — **non-commercial use only**. For commercial redistribution under MIT, build with `npm run build:commercial` or `scripts/package-win.ps1 -Commercial`, which strips all sprites and disables built-in sprite loading. See [`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md) and [`packages/web-ui/public/theme/sprites/LICENSE.md`](packages/web-ui/public/theme/sprites/LICENSE.md) for full attribution.
