<h1 align="center">HyperADE</h1>

<p align="center">
  <strong>Lightweight multi-machine AI Agent control room + 100 GiB LAN file drop.</strong><br/>No Docker. No Electron. Zero required pip packages. Run one cockpit across the machines you already own.
</p>

<p align="center">
  <a href="LICENSE"><img src="https://img.shields.io/badge/MIT-License-0f766e" alt="MIT License" /></a>
  <a href="#30-second-quickstart"><img src="https://img.shields.io/badge/Python-3.10%2B-3776ab" alt="Python 3.10+" /></a>
  <a href="docs/architecture.md"><img src="https://img.shields.io/badge/Zero-Docker-0f766e" alt="Zero Docker" /></a>
  <a href="packages/desktop-shell-win/README.md"><img src="https://img.shields.io/badge/Zero-Electron-0f766e" alt="Zero Electron" /></a>
  <a href="packages/desktop-shell-win/README.md"><img src="https://img.shields.io/badge/2.48%20MiB-Windows%20Portable-334155" alt="2.48 MiB Windows Portable" /></a>
</p>

<p align="center">
  <strong>English</strong> · <a href="README.zh-CN.md">简体中文</a> · <a href="docs/architecture.md">Architecture</a> · <a href="docs/adapter-guide.md">Build an Adapter</a> · <a href="THIRD_PARTY_NOTICES.md">Notices &amp; Credits</a>
</p>

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/hero-dark.svg" />
    <img src="docs/hero-light.svg" alt="HyperADE dual-node Tailscale mesh visual" width="100%" />
  </picture>
</p>

---

## Why HyperADE?

Running coding agents across a workstation, a spare laptop, and your phone usually drags in Docker stacks, Electron shells, or fragile terminal forwarding. **HyperADE** keeps every machine symmetric and featherweight:

- **One unified cockpit for desktop & mobile:** Monitor **Codex**, **Claude Code**, and **Agy ACP** sessions, stop runs, handle supported approvals, and preview sandboxed artifacts.
- **Projects, models, and chat attachments:** Create a project under a node workspace with optional Git initialization. Choose a model and reasoning effort where the adapter supports them, or keep its defaults. Attach files or images by picking, dropping, or pasting an image (up to eight files per turn, 25 MiB each).
- **Mid-turn steering across all bundled adapters:** Codex and the live demo steer natively. Claude Code and Agy ACP stop the current turn and resume with context; the composer shows a hint before you steer.
- **Zero-dependency Python 3.10+ core:** Both `hub-gateway` and `node-agent` run on pure Python standard library (`dependencies = []`) — no containers, no virtualenvs, no heavy frameworks.
- **Symmetric multi-machine Tailscale mesh:** Auto-discover tailnet peers, pair in 60 seconds with a 6-digit one-time code, complete a **1-RTT Ed25519 + X25519** forward-secret handshake, then authenticate every request with C-accelerated **HMAC-SHA256**.
- **100 GiB LAN Drop v2 & sandboxed previews:** Stream multi-gigabyte files in 8 MiB chunks with constant 64 KiB I/O buffers and atomic no-overwrite publication; preview HTML/image artifacts inside strict CSP + `sandbox="allow-scripts"` isolation.
- **Built-in LIVE DEMO & custom theming:** Explore the full UI in seconds with zero CLI logins required; switch between flat dark/light presets, upload local wallpapers and node icons, or toggle an optional community companion sprite pack.

```mermaid
flowchart LR
    Browser["Desktop browser / mobile PWA"] --> Hub["hub-gateway: UI + API + SSE"]
    Shell["Windows WebView2 shell"] -->|"Loopback Nonce/Proof + Job Object"| Hub
    Hub -->|"In-process embedded NodeApp"| Local["Local node"]
    Hub -->|"1-RTT Ed25519/X25519 + HMAC-SHA256 over Tailscale"| Remote["Remote node-agent"]
    Local --> Agents["Codex · Claude Code · Agy ACP"]
    Remote --> RemoteAgents["Remote CLI adapters"]
```

## Small by design, measured at v0.1

| Measure | HyperADE (v0.1 measured) | Heavyweight reference |
| --- | --- | --- |
| Backend runtime | **0 required pip packages** on Python 3.10+ (`-S` clean stdlib verified) | [Docker deployments](https://docs.docker.com/learn/content/what-is-a-container/) require container runtimes and multi-hundred-MB images |
| Web UI bundle (gzip; Commander update) | **17.07 KiB** entry JS · **21.06 KiB** entry JS + CSS · **28.70 KiB** entry + default `Commander` route (budget `< 60 KiB`) | Preact + Vite; 4 lazy route chunks |
| Windows desktop package | **2.48 MiB** complete portable bundle (WPF/WebView2 shell + Hub + Web UI); `HyperADEShell.exe` **148.5 KiB** | **~150+ MiB** illustrative [Electron](https://www.electronjs.org/docs/latest/) baseline (not a matched build) |
| Mesh control-plane handshake | **13.56 ms** stdlib RFC 8032 Ed25519 + RFC 7748 X25519 1-RTT forward-secret exchange (**30 min** session TTL) | Pure Python stdlib; Ed25519 optionally accelerates if `cryptography` is installed |
| Mesh data-plane auth | **15.5 µs/op** C-accelerated stdlib [HMAC-SHA256](https://docs.python.org/3.10/library/hmac.html#hmac.digest) (**64,424 ops/s**, **328×** faster than per-request Ed25519) | Microbenchmark comparison against per-request Ed25519 signing |
| Drop v2 streaming | **2,409 MiB/s** local 64 MiB streaming benchmark; up to **100 GiB/file**, **8 MiB** chunks, **64 KiB** buffer | Hub keeps standard 8 MiB chunks in memory; atomic no-overwrite commit on Windows & POSIX |

*Measured on Python 3.10.11 with zero third-party pip packages (`python -S`). Windows portable size excludes system-installed .NET 8 Desktop Runtime, WebView2 Evergreen Runtime, and Python. The shell verifies loopback Nonce/Proof before exchanging a one-use browser ticket and supervises its spawned Hub inside a Windows Job Object for clean child-tree exit.*

## 30-second Quickstart

Run from the repository root in PowerShell with Python 3.10+ on `PATH` (no `pip install` needed). Set `PYTHONPATH` in each terminal you use:

```powershell
$env:PYTHONPATH = @(
  'packages/hub-gateway', 'packages/node-agent', 'packages/protocol',
  'packages/loopback-auth', 'packages/mesh-auth', 'packages/drop-v2',
  'packages/artifact-sandbox', 'packages/adapters/base',
  'packages/adapters/codex', 'packages/adapters/claude-code', 'packages/adapters/agy-acp'
) -join [IO.Path]::PathSeparator
```

### Option 1: LIVE DEMO (no CLI, account, or second machine required)

Point the demo at an existing Web UI build; if you do not have one yet, run the build steps in Option 2 first. Node.js is not required to run a built demo.

```powershell
python -B -m hyperade_hub_gateway --demo --data-dir ./data-demo --web-dist packages/web-ui/dist
```

### Option 2: Real single-node mode (one Hub process, embedded local node)

Build the Web UI once (Node.js is build-time only), ensure the CLI you want to use (`codex`, `claude`, or `agy`) is on `PATH` and signed in, then start the Hub (do not run simultaneously with the demo on the default token):

```powershell
Push-Location packages/web-ui
npm install
npm run build
Pop-Location
python -B -m hyperade_hub_gateway --data-dir ./data-local --web-dist packages/web-ui/dist
```

### Open in your browser (authenticated via one-use ticket)

With the Hub running on `127.0.0.1:18089`, run in a second terminal with the same `PYTHONPATH`. The helper verifies the Hub's Nonce/Proof first, then requests a 30-second single-use ticket:

```powershell
$ticket = python -B -c 'from hyperade_loopback_auth import browser_ticket; print(browser_ticket())'
if ($LASTEXITCODE -eq 0) { Start-Process "http://127.0.0.1:18089/?ticket=$ticket" }
```

> Want a native frameless Windows app instead? Run `scripts/package-win.ps1` to assemble the **2.48 MiB** `dist/HyperADE-win-x64/` portable directory, or see [`packages/desktop-shell-win/README.md`](packages/desktop-shell-win/README.md).

## Tailscale auto-discovery + 6-digit pairing

1. Sign both machines in to the same Tailscale tailnet and restrict TCP `18090` to **trusted operators and devices**. HyperADE's [discovery](packages/hub-gateway/hyperade_hub_gateway/tailscale.py) reads `tailscale status --json` to list tailnet peers without port-scanning.
2. On the remote machine, set `PYTHONPATH` as above and start `node-agent` bound to its Tailscale IPv4 address:

   ```powershell
   python -B -m hyperade_node_agent --host (tailscale ip -4) --node-id workbench --name Workbench --data-dir ./data-node --drop-dir ./received --print-pair-code
   ```

3. In the Hub's **Mesh** view (`节点组网`), pick the peer, click **输入配对码**, and enter the 6-digit code (including any leading zero) within **60 seconds** (single-use, locks out after 5 failures, defaults to port `18090`).
4. Confirm the peer's Ed25519 public key out of band. Both Hub (`identity/`) and Node Agent (`node.key`, protected by Windows DACL or POSIX `0600`) persist their identities across restarts automatically.

## Standalone zero-dependency packages

Every core building block lives in its own package and can be vendored or copied directly into other Python 3.10+ / .NET 8 projects:

| Package | What you can reuse directly |
| --- | --- |
| [`loopback-auth`](packages/loopback-auth/README.md) | Private loopback tokens (Windows DACL / POSIX `0600`), Nonce/Proof anti-hijack handshake, one-use browser tickets |
| [`mesh-auth`](packages/mesh-auth/README.md) | Pure-stdlib RFC 8032 Ed25519 + RFC 7748 X25519 1-RTT session establishment and directional HMAC-SHA256 verification |
| [`drop-v2`](packages/drop-v2/README.md) | 100 GiB chunked transfer engine, atomic no-overwrite publication, Windows NTFS junction & 8.3 short-path hardening |
| [`artifact-sandbox`](packages/artifact-sandbox/README.md) | Scoped expiring capability links, strict HTML/image sandbox CSP headers, sensitive-file denylist |
| [`desktop-shell-win`](packages/desktop-shell-win/README.md) | Framework-dependent Windows x64 WPF + WebView2 host with Job Object child reaping and system tray support |

## Bundled adapters & v0.1 scope

All three adapters implement one shared contract and pass the same `AdapterContractMixin` test suite. Line counts reflect production `.py` files only (excluding tests and docs):

| Adapter | Sessions and native transport | Steer | Implementation |
| --- | --- | --- | ---: |
| [`codex`](packages/adapters/codex/README.md) | CLI and Desktop sessions exposed by the resident `codex app-server --listen stdio://` | Native | 693 lines |
| [`agy-acp`](packages/adapters/agy-acp/README.md) | Local Antigravity GUI history and CLI turns via resident `agy acp`; registered by default when the adapter is available, with normal CLI permission checks | Restart | 722 lines |
| [`claude-code`](packages/adapters/claude-code/README.md) | Per-turn `claude -p --output-format stream-json` with `--resume` | Restart | 447 lines |
| Live demo | In-memory simulation; no CLI, real project folders, or Git initialization | Native | — |

v0.1 targets **trusted personal / single-operator machines**, not public multi-tenant hosting. Agents retain their own native tool permissions. Access to Desktop or GUI history does not imply control of a turn already running in that application. Agy ACP only applies explicit model and reasoning settings when the session advertises those options. Custom in-process adapters can be registered via `PluginRegistry` (see [`docs/adapter-guide.md`](docs/adapter-guide.md)); Gemini CLI, OpenCode, and Cursor are planned future integrations.

## License & artwork notice

- **Source code:** [MIT License](LICENSE).
- **Optional companion sprites (`packages/web-ui/public/theme/sprites/`):** Off by default and **excluded from MIT**. Derived from [`lmy414/ai-chan-sheets`](https://github.com/lmy414/ai-chan-sheets) ([CC BY-NC-SA 4.0](https://creativecommons.org/licenses/by-nc-sa/4.0/)) and original character art by **ZipZipPipe（胖次狐）** / **上善无形** — **non-commercial use only**. See [`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md) and [`packages/web-ui/public/theme/sprites/LICENSE.md`](packages/web-ui/public/theme/sprites/LICENSE.md) for full attribution and commercial-build exclusion instructions.
