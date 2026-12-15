<h1 align="center">HyperADE</h1>

<p align="center">
  <strong>One control plane for local GPU workloads and AI agents.</strong><br/>Run it across a GPU workstation, a portable secondary device, and a mobile PWA. Switch local models, coordinate agents, take over customer conversations, and move files up to 100 GiB over your private network.
</p>

<p align="center">
  <a href="LICENSE"><img src="https://img.shields.io/badge/MIT-License-0f766e" alt="MIT License" /></a>
  <a href="#30-second-quickstart"><img src="https://img.shields.io/badge/Python-3.10%2B-3776ab" alt="Python 3.10+" /></a>
  <a href="docs/architecture.md"><img src="https://img.shields.io/badge/Zero-Docker-0f766e" alt="Zero Docker" /></a>
  <a href="packages/desktop-shell-win/README.md"><img src="https://img.shields.io/badge/Zero-Electron-0f766e" alt="Zero Electron" /></a>
  <a href="packages/desktop-shell-win/README.md"><img src="https://img.shields.io/badge/2.95%20MiB-Windows%20Portable-334155" alt="2.95 MiB Windows Portable" /></a>
</p>

<p align="center">
  <strong>English</strong> · <a href="README.zh-CN.md">简体中文</a> · <a href="docs/architecture.md">Architecture</a> · <a href="docs/adapter-guide.md">Build an Adapter</a> · <a href="THIRD_PARTY_NOTICES.md">Notices &amp; Credits</a>
</p>

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/hero-dark.png" />
    <img src="docs/hero-light.png" alt="HyperADE v0.3.5 War-Room HUD desktop and mobile interface" width="100%" />
  </picture>
</p>

---

## Why HyperADE?

In a **full production deployment**, HyperADE gives you one place to run local AI workloads, coordinate agents, and pick up work from another device without moving your models to the cloud.

- **One control plane across three devices:** Dispatch and monitor work from a GPU workstation, a portable secondary device, or the mobile PWA commander. The phone is a control surface, not just a status display.
- **Hot-swappable GPU model slots:** Switch between self-hosted LLMs, commercial customer-service RAG, and local audio/video generation. A mutex and a switch queue serialize model changes so competing workloads cannot claim the same GPU at once.
- **Live agent topology and telemetry:** Coordinate Codex, Antigravity (`agy-acp`), Claude Code, and DSH across devices. A silent background sentinel under 10 MB supports real-time monitoring, including hardware and audio telemetry.
- **Live customer-service takeover:** Switch an active conversation between AI and human handling. Both modes share persistent anti-resend write locks; a missing delivery receipt leaves the send unconfirmed and never triggers an automatic resend.
- **Briefings and 100 GiB LAN Drop:** Deduplicated briefings keep devices in sync without repeating the same updates. Drop v2 transfers up to **100 GiB per file** in 8 MiB chunks by default, resumes from the receiver's confirmed offset while the session is active, and sandboxes HTML and image previews.
- **Lightweight native runtime:** A native Windows WebView2 shell and mobile PWA, with no Electron, no Docker, and zero required pip packages for the control-plane runtime. The production warm-path figure is **P95 < 0.3 ms**; it is not an end-to-end latency measurement or a result from the v0.2 table below.
- **Private, zero-trust mesh:** Node-to-node traffic stays on Tailscale. Windows device identity uses hardware-backed **RSA-3072** via Windows CNG; mesh peers use a **1-RTT Ed25519 + X25519** handshake and **HMAC-SHA256** request authentication. Cloudflare Access gates mobile sign-in with OTP and JWT validation. No HyperADE service ports are exposed to the public internet.

### What this MIT open-core repository ships (v0.3.5)

The open-core repository includes the symmetric hub and node runtime, Windows WebView2 shell, chamfered War-Room web UI (dark/light/geek presets + per-theme local wallpapers and node icons), **Extension API v1** (4 UI slot kinds + bounded node telemetry), agent adapters, Tailscale pairing and mesh authentication (with unauthenticated `/node/v1/health` separated from authenticated `/node/v1/status`), **Drop v2** with sandboxed previews and **Drop → Commander media handoff**, **read-only Git Diff**, **7-channel notifications** (Feishu, DingTalk, WeCom, Telegram, Bark, ntfy, Webhook), **mobile QR onboarding**, and optional Cloudflare Access JWT validation. It does **not** ship private GPU schedulers, customer-service takeover workflows, personal briefing feeds, CNG-backed device identity, or private mobile gateway deployments — those plug in externally via `--ext-dir`.

Use the bundled UI to follow sessions, inspect read-only Git diffs, steer or stop supported runs, and handle approvals. Model and reasoning settings depend on the adapter; project creation and chat attachments are available. Per-thread write leases protect against conflicting writes. LIVE DEMO uses simulated nodes and requires no agent login.

The diagram, v0.3.5 measurements, and quickstart below describe the open-core bundle.

```mermaid
flowchart LR
    Browser["Desktop browser / mobile PWA"] --> Hub["hub-gateway: UI + API + SSE"]
    Shell["Windows WebView2 shell"] -->|"Loopback Nonce/Proof + Job Object"| Hub
    Hub -->|"In-process embedded NodeApp"| Local["Local node"]
    Hub -->|"1-RTT Ed25519/X25519 + HMAC-SHA256 over Tailscale"| Remote["Remote node-agent"]
    Local --> Agents["Codex · Claude Code · Universal ACP · Pi RPC · DSH"]
    Remote --> RemoteAgents["Remote CLI adapters"]
```

## Small by design, measured at v0.3.5

| Measure | HyperADE (v0.3.5 measured) | Heavyweight reference |
| --- | --- | --- |
| Backend runtime | **0 required pip packages** on Python 3.10+ (`-S` clean stdlib verified across 18 test suites) | [Docker deployments](https://docs.docker.com/learn/content/what-is-a-container/) require container runtimes and multi-hundred-MB images |
| Web UI bundle (gzip) | **40.24 KiB** entry JS + CSS · **55.62 KiB** desktop board · **56.99 KiB** mobile topology · **57.71 KiB** desktop cloud (all `< 60 KiB`) | Preact + Vite; lazy route, modal, and plugin chunks |
| Windows desktop package | **2.95 MiB** complete portable bundle (WPF/WebView2 shell + Hub + all 18 modules + Web UI + license notices); `HyperADEShell.exe` **148.5 KiB** | **~150+ MiB** illustrative [Electron](https://www.electronjs.org/docs/latest/) baseline (not a matched build) |
| Mesh control-plane handshake | **13.56 ms** (v0.2 baseline) stdlib RFC 8032 Ed25519 + RFC 7748 X25519 1-RTT forward-secret exchange (**30 min** session TTL) | Pure Python stdlib; Ed25519 optionally accelerates if `cryptography` is installed |
| Mesh data-plane auth | **15.5 µs/op** (v0.2 baseline) C-accelerated stdlib [HMAC-SHA256](https://docs.python.org/3.10/library/hmac.html#hmac.digest) (**64,424 ops/s**, **328×** faster than per-request Ed25519) | Microbenchmark comparison against per-request Ed25519 signing |
| Drop v2 streaming | **2,409 MiB/s** (v0.2 local 64 MiB benchmark); up to **100 GiB/file**, **8 MiB** chunks, **64 KiB** buffer | Hub keeps standard 8 MiB chunks in memory; atomic no-overwrite commit on Windows & POSIX |

*Measured on Python 3.10.11 with zero third-party pip packages (`python -S`). Windows portable size excludes system-installed .NET 8 Desktop Runtime, WebView2 Evergreen Runtime, and Python. The shell verifies loopback Nonce/Proof before exchanging a one-use browser ticket and supervises its spawned Hub inside a Windows Job Object for clean child-tree exit.*

## 30-second Quickstart

From the repository root, run `python3 scripts/hyperade.py hub|node|demo` with Python 3.10+. No `PYTHONPATH` or pip setup is needed on Linux, macOS, or Windows. On Windows use `python` if that is the command on your `PATH`.

### Option 1: LIVE DEMO (no CLI, account, or second machine required)

Point the demo at an existing Web UI build; if you do not have one yet, run the build steps in Option 2 first. Node.js is not required to run a built demo.

```powershell
python -B scripts/hyperade.py demo --data-dir ./data-demo --web-dist packages/web-ui/dist
```

### Option 2: Real single-node mode (one Hub process, embedded local node)

Build the Web UI once (Node.js is build-time only), ensure the CLI you want to use (`codex`, `claude`, or `agy`) is on `PATH` and signed in, then start the Hub (do not run simultaneously with the demo on the default token):

```powershell
Push-Location packages/web-ui
npm install
npm run build
Pop-Location
python -B scripts/hyperade.py hub --data-dir ./data-local --web-dist packages/web-ui/dist
```

### Open in your browser (authenticated via one-use ticket)

With the Hub running on the default loopback address, run this from the repository root in a second terminal. The helper verifies the Hub's Nonce/Proof before requesting a 30-second single-use ticket.

```powershell
$ticket = python -B -c 'from scripts.hyperade import add_package_paths; add_package_paths(); from hyperade_loopback_auth import browser_ticket; print(browser_ticket())'
if ($LASTEXITCODE -eq 0) { Start-Process "http://127.0.0.1:18089/?ticket=$ticket" }
```

> Want a native frameless Windows app instead? Run `scripts/package-win.ps1` (or `scripts/package-win.ps1 -Commercial` for a zero-sprite MIT commercial build) to assemble the **2.95 MiB** `dist/HyperADE-win-x64/` portable directory, or see [`packages/desktop-shell-win/README.md`](packages/desktop-shell-win/README.md).

## Tailscale auto-discovery + 6-digit pairing

1. Sign both machines in to the same Tailscale tailnet and restrict TCP `18090` to **trusted operators and devices**. HyperADE's [discovery](packages/hub-gateway/hyperade_hub_gateway/tailscale.py) reads `tailscale status --json` to list tailnet peers without port-scanning.
2. On the remote machine, start the Node Agent bound to its Tailscale IPv4 address:

   ```powershell
   python -B scripts/hyperade.py node --host (tailscale ip -4) --node-id workbench --name Workbench --data-dir ./data-node --drop-dir ./received --print-pair-code
   ```

3. In the Hub's **Topology** view (`多机拓扑图`), open **Tailscale 发现与配对** from the center Patch Bay, pick the peer, click **输入配对码**, and enter the 6-digit code (including any leading zero) within **60 seconds** (single-use, locks out after 5 failures, defaults to port `18090`).
4. Confirm the peer's Ed25519 public key out of band. Both Hub (`identity/`) and Node Agent (`node.key`, protected by Windows DACL or POSIX `0600`) persist their identities across restarts automatically.
5. To end a pairing, use **Revoke & Unpair** (`解除配对`). The Hub always removes its local pairing on success; if the peer is unreachable, remote revocation is not confirmed.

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

## License & artwork notice

- **Source code:** [MIT License](LICENSE).
- **Optional companion sprites (`packages/web-ui/public/theme/sprites/`):** Enabled by default in standard non-commercial builds (can be toggled off in Appearance settings) and **excluded from MIT**. Derived from [`lmy414/ai-chan-sheets`](https://github.com/lmy414/ai-chan-sheets) ([CC BY-NC-SA 4.0](https://creativecommons.org/licenses/by-nc-sa/4.0/)) and original character art by **ZipZipPipe（胖次狐）** / **上善无形** — **non-commercial use only**. For commercial redistribution under MIT, build with `npm run build:commercial` or `scripts/package-win.ps1 -Commercial`, which strips all sprites and disables built-in sprite loading. See [`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md) and [`packages/web-ui/public/theme/sprites/LICENSE.md`](packages/web-ui/public/theme/sprites/LICENSE.md) for full attribution.
