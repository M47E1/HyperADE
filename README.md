# HyperADE

**One cockpit for your coding agents, on the machines you already own.**

[![MIT](https://img.shields.io/badge/license-MIT-blue)](LICENSE)
![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B-3776AB)
![Zero Docker](https://img.shields.io/badge/Docker-not_required-16803c)
![Zero Electron](https://img.shields.io/badge/Electron-not_required-16803c)

[简体中文](README.zh-CN.md) · [Architecture](docs/architecture.md) · [Build an adapter](docs/adapter-guide.md)

Follow a coding session, respond to supported approvals, preview artifacts, and drop files onto another machine from the same desktop or mobile web UI. The Python 3.10+ backend is standard-library only (`dependencies = []`): no Docker, no Electron, no heavy backend framework. Real turns use the agent CLIs you install and sign in to separately.

```mermaid
flowchart LR
    Browser["Desktop browser / mobile PWA"] --> Hub["hub-gateway: UI + API + SSE"]
    Shell["Windows WebView2 shell"] -->|"Loopback proof"| Hub
    Hub -->|"In-process by default with node-agent on the import path"| Local["Local node"]
    Hub -->|"Paired mesh over Tailscale"| Remote["Remote node-agent"]
    Local --> Agents["Local CLI adapters"]
    Remote --> RemoteAgents["Remote CLI adapters"]
```

## Small by design, measured at v0.1

| Measure | HyperADE | Electron / Docker-heavy reference |
| --- | --- | --- |
| Backend runtime | **0 required pip packages** on Python 3.10+; no container image | A [Docker-based deployment](https://docs.docker.com/learn/content/what-is-a-container/) requires a container runtime and images; size depends on the stack |
| Initial Web UI, gzip | **15.5 KiB** entry JS (the `index` chunk); **19.3 KiB** entry JS + CSS, about one-third of the **60 KB** budget | No comparable UI bundle measured |
| UI build | Preact + Vite, **~194 ms** Vite build; **4** lazy route chunks, **1.9–5.5 KiB** each gzipped | No comparable build measured |
| Windows desktop | **148.5 KiB** `HyperADEShell.exe`; **2.10 MiB** full .NET 8 WebView2 shell release directory | **~150+ MiB** illustrative [Electron](https://www.electronjs.org/docs/latest/) reference, not a matched build |
| Mesh handshake | **13.56 ms** for one stdlib Ed25519 + X25519 1-RTT forward-secret exchange; default session lifetime **30 min** | No cross-stack measurement |
| Mesh request authentication | **15.5 µs/op** for C-accelerated stdlib [HMAC-SHA256](https://docs.python.org/3.10/library/hmac.html#hmac.digest) (**64,424 request-auth operations/s**, **328×** faster than the per-request Ed25519 baseline) | Comparison is to the Ed25519 microbenchmark, not HTTP throughput |
| Drop v2 | **2,409 MiB/s** in a local **64 MiB** streaming benchmark; up to **100 GiB** per file, **8 MiB** default chunks, **64 KiB** streaming buffer | Local streaming result, not a LAN or container throughput claim |

Python benchmarks used **Python 3.10.11 with zero pip dependencies**. Shell sizes exclude the separately installed .NET Desktop and WebView2 runtimes, Python and the Hub. The shell checks loopback Nonce/Proof before using a backend and manages the process it starts through an unnamed stdin pipe. One responsive Web UI serves desktop and mobile, with a home-screen manifest (no offline agent operations) and no left accent borders. The first route loads on demand, so the entry-bundle figures do not include its lazy chunk.

## 30-second Quickstart

Run from the repository root in PowerShell with Python 3.10+ on `PATH`. No `pip install` is needed. Run this import-path setup in each terminal you use below:

```powershell
$env:PYTHONPATH = @(
  'packages/hub-gateway', 'packages/node-agent', 'packages/protocol',
  'packages/loopback-auth', 'packages/mesh-auth', 'packages/drop-v2',
  'packages/artifact-sandbox', 'packages/adapters/base',
  'packages/adapters/codex', 'packages/adapters/claude-code'
) -join [IO.Path]::PathSeparator
```

**LIVE DEMO — no Node.js, CLI, account, or network peer required.** Start the bundled demo page and two simulated nodes. Try a turn or a demo Drop; uploads are not saved to a receive directory.

```powershell
python -B -m hyperade_hub_gateway --demo --data-dir ./data-demo
```

**Real single-node mode — one Hub process, no pairing.** For the full browser UI, build it once (Node.js and npm are build-time tools). Make an authenticated Codex or Claude Code CLI available on `PATH`, then run this **instead of** the demo:

```powershell
Push-Location packages/web-ui
npm install
npm run build
Pop-Location
python -B -m hyperade_hub_gateway --data-dir ./data-local --web-dist packages/web-ui/dist
```

**Open either mode.** With the Hub running on `127.0.0.1:18089`, run in a second terminal with the same import-path setup. The helper verifies the Hub before requesting a one-use browser ticket; the ticket expires in 30 seconds.

```powershell
$ticket = python -B -c 'from hyperade_loopback_auth import browser_ticket; print(browser_ticket())'
if ($LASTEXITCODE -eq 0) { Start-Process "http://127.0.0.1:18089/?ticket=$ticket" }
```

Use one default-token Hub per user profile; the demo and real commands share the local token location even with different data directories. Without `--web-dist`, the bundled page is a demo launcher, not the real Commander UI. See [Hub Gateway](packages/hub-gateway/README.md) for server flags, [Web UI](packages/web-ui/README.md) for frontend development, and [Windows shell](packages/desktop-shell-win/README.md) for native desktop setup.

## Tailscale auto-discovery + 6-digit pairing

1. Sign the Hub machine and the new node in to the same tailnet. Keep the Hub in real mode with the full Web UI. Allow **only trusted operators and devices** to reach the node on TCP `18090`. HyperADE's [discovery](packages/hub-gateway/hyperade_hub_gateway/tailscale.py) reads [`tailscale status --json`](https://tailscale.com/docs/reference/tailscale-cli#status); it lists tailnet devices, not a scan for running HyperADE agents.
2. On the other machine, run the import-path setup from the repository root, then start the node on its Tailscale IPv4 address. Use a unique node ID and private state and receive directories:

   ```powershell
   python -B -m hyperade_node_agent --host (tailscale ip -4) --node-id workbench --name Workbench --data-dir ./data-node --drop-dir ./received --print-pair-code
   ```

3. In the Hub's **Mesh** view (`节点组网`), select the discovered device, choose **输入配对码**, and enter the exact code (including any leading zero) within **60 seconds**. It is single-use and stops working after five failures. Discovery does not provide a port; this UI flow uses `18090`. Check that the node shows up under paired nodes.
4. Confirm the peer identity and public key through a trusted channel. The six-digit code is not a substitute for transport protection. Preserve the Hub registry and its `identity/` directory. The remote Windows CLI node uses an in-memory key by default, so restarting it changes its identity; for a stable identity, see the [Node Agent embedding options](packages/node-agent/README.md).

## Standalone copy-paste packages

Copy the Python import directories or put the package roots on `PYTHONPATH`. Each link explains the integration boundary and any additional runtime requirements.

| Package | Take it for |
| --- | --- |
| [`loopback-auth`](packages/loopback-auth/README.md) | Private local tokens, Nonce/Proof, and one-use browser tickets |
| [`mesh-auth`](packages/mesh-auth/README.md) | RFC 8032 Ed25519 identity, RFC 7748 X25519 key exchange, and directional HMAC-SHA256; Ed25519 alone can use optional `cryptography` |
| [`drop-v2`](packages/drop-v2/README.md) | Chunked uploads, atomic publication without overwrite, Windows NTFS junction and 8.3 alias checks |
| [`artifact-sandbox`](packages/artifact-sandbox/README.md) | Scoped artifact links, sandbox response policy, and sensitive-path checks |
| [`desktop-shell-win`](packages/desktop-shell-win/README.md) | Framework-dependent Windows x64 WPF/WebView2 host; copy its full release directory, not just the executable |

## v0.1 scope & plugin roadmap

The three bundled adapters share the same six-test `AdapterContractMixin` suite. Line counts cover Python implementation files only, not tests or docs.

| Adapter | Native transport | Lines |
| --- | --- | ---: |
| [`codex`](packages/adapters/codex/README.md) | Resident `codex app-server --listen stdio://` | 539 |
| [`agy-acp`](packages/adapters/agy-acp/README.md) | Resident `agy acp`; not enabled by the Hub's default local setup | 549 |
| [`claude-code`](packages/adapters/claude-code/README.md) | Per-turn `claude -p --output-format stream-json`; adds `--resume` for an existing session | 450 |

v0.1 is for trusted operators, not public or multi-tenant hosting. Agents keep their own capabilities and permission rules; read the ACP adapter's permission warning before enabling it. Today you can explicitly register an in-process adapter on a Node Agent. Gemini CLI, OpenCode, and Cursor are candidates, not bundled integrations. General plugin discovery, new adapter IDs in the stock Hub/UI, and third-party request hooks are not shipped. See the [adapter guide](docs/adapter-guide.md) for what can be integrated now and what needs host changes.

[MIT license](LICENSE) · [Third-party notices and sprite release blocker](THIRD_PARTY_NOTICES.md)
