# HyperADE v0.4.1 architecture and security model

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

- **Source launcher:** `python3 scripts/hyperade.py hub|node|demo|up|doctor` dispatches to the CLIs without a dependency install or manual `PYTHONPATH`; use `python` where that is the Windows executable name.
- [**`node-agent`**](../packages/node-agent/README.md) owns adapter calls, node-wide events, incoming Drop files, and artifact grants. Run it as an HTTP service (default `127.0.0.1:18090`) or embed `NodeApp` with no listener. Its CLI runs a node, not a browser-facing Hub.
- [**`hub-gateway`**](../packages/hub-gateway/README.md) serves the UI and API on one origin (default `127.0.0.1:18089`). It can embed the local `NodeApp`, fall back to a lightweight host, and proxy authenticated requests to other machines' Node Agents. The roles are symmetric across machines: either can run its own Hub and serve its own Node Agent. There is no automatic Hub election, Hub-to-Hub replication, or reverse grant from a one-way pairing.
- **Events:** The Node Agent streams `GET /node/v1/events?since=N`. The Hub collects local and remote events and gives them a single sequence for `GET /api/events?since=N`. Replay is bounded and in memory. On foreground or network recovery the UI reconnects immediately, refreshes the mesh and known active threads, and replays retained events when possible. An out-of-window cursor gets `409`; recovery then reconnects without that cursor. LIVE DEMO uses simulated nodes and resets the Hub event stream on mode switches.
- **Write leases:** The Node Agent serializes writes to a thread, rejecting concurrent writes with `409 thread_busy` and outdated `expected_turn_seq` with `409 stale_turn_seq`. Starts return `turn_seq`; the UI rereads detail after steer/stop and on a conflict. This is per thread and process, not a distributed lock. An interrupted write is not silently replayed by the UI.
- **Adapter transports:** A universal ACP stdio engine drives Antigravity, OpenCode, Gemini CLI, the experimental Kimi Code and Qwen Code presets, and custom `HYPERADE_ACP_CUSTOM` entries. Pi uses native RPC, while DSH uses its generic adapter. Codex, Claude Code, and Antigravity are live-tested; OpenCode, Gemini CLI, Pi RPC, and DSH are protocol-tested and contract-verified. See the [adapter guide](adapter-guide.md) for verification boundaries. ACP and Pi expose live approvals in thread detail so the UI can restore prompts after a disconnect.

| Surface | v0.4.1 routes |
| --- | --- |
| Hub bootstrap | `GET /api/health`, `POST /api/browser/ticket` |
| Hub discovery and pairing | `GET /api/mesh/state`, `GET /api/mesh/discover`, `POST /api/mesh/pair`, `POST /api/mesh/unpair` |
| Hub preferences and demo | `GET/POST /api/theme`, `POST /api/theme/upload`, `GET /theme-custom/{name}`, `POST /api/demo/toggle` |
| Notifications and phone onboarding | `GET/POST /api/notify/config`, `POST /api/notify/test`, `GET /api/onboarding/qr` (ticket-free IP URL) |
| Setup and Host Node (loopback owner only; blocked over tunnels) | `GET /api/setup/state`, `POST /api/setup/rescan`, `POST /api/setup/custom-acp`, `POST /api/setup/ext-dirs`, `GET /api/mesh/host-node`, `POST /api/mesh/host-node/enable`, `POST /api/mesh/host-node/code`, `POST /api/mesh/host-node/disable` |
| Mobile and Cloudflare onboarding (loopback owner only) | `POST /api/onboarding/mobile-access`, `GET /api/onboarding/cloudflare`, `POST /api/onboarding/cloudflare/config`, `POST /api/onboarding/cloudflare/toggle`, `POST /api/onboarding/cloudflare/rescan` |
| Ephemeral compute and reverse tunnel | `POST /api/mesh/ephemeral-invite`, `GET /api/mesh/ephemeral/worker.py`, `POST /api/mesh/ephemeral/connect`, `POST /api/mesh/ephemeral/poll`, `POST /api/mesh/ephemeral/reply`, `POST /api/mesh/ephemeral/disconnect`, `GET /api/compute/{node_id}/v1/models`, `POST /api/compute/{node_id}/v1/chat/completions`, `GET /api/compute/{node_id}/snippet`, `POST /api/compute/{node_id}/bind` |
| Local desktop updater (owner on a non-borrowed loopback-only listener) | `GET /api/system/update/check`, `POST /api/system/update/apply` (requires the primary token and no `Origin` header) |
| Node bootstrap | `GET /node/v1/health` (public within the IP allowlist), `POST /node/v1/pair` (code), `POST /node/v1/handshake` (signed hello) |
| Node session | `GET /node/v1/status`, `GET /node/v1/events`, `POST /node/v1/mesh/revoke` (authenticated peer revokes itself) |
| Agent dispatch | Hub `/api/nodes/{id}/agents/{adapter}/…` maps to Node `/node/v1/agents/{adapter}/…`; see the [Web UI route table](../packages/web-ui/README.md) for method and suffix details |
| Workspace and Git | Under each agent: `GET/POST /workspaces`, `GET /git/summary` and `GET /git/diff` for a registered `workspace_id`. JSON results are bounded below 1 MiB before adding workspace fields; check `truncated` before treating a list or patch as complete. |
| Writable Git | Under each agent: `POST /git/stage`, `/git/unstage`, `/git/discard`, `/git/discard/undo`, `/git/commit`, `/git/merge`, `/git/merge/abort`, `/git/push`, `/git/pr`; `GET /git/pr/status?workspace_id=…`. Each write uses a registered `workspace_id` in its JSON body. |
| Thread checkpoints | Under each agent: `GET /threads/{tid}/checkpoints`, `GET /threads/{tid}/checkpoints/{seq}/diff`, `POST /threads/{tid}/checkpoints/{seq}/restore`. Restore is disabled in demo mode and during a known active workspace turn. A new after-turn snapshot emits `turn.checkpoint` with the turn ID and sequence; counts are in the checkpoint list. |
| Drop and artifacts | Add to `/api/nodes/{id}` on the Hub or `/node/v1` on the Node Agent: `POST /drop/init`, `/drop/chunk`, `/drop/status`, `/drop/finish`, `/drop/cancel`; `GET /drop/recent` and `/artifacts/{kind}/{cap_id}` |
| Handoff and media | `POST /api/drop/handoff` stages a named file locally via `POST /node/v1/drop/handoff` or relays it via `POST /node/v1/drop/read` and `POST /node/v1/media`. Browsers can upload to `POST /api/nodes/{id}/media`, not the raw Drop read endpoint. |
| Opt-in extensions | `GET /api/extensions`, `GET /api/ext-assets/{ext}/ui/…`, `GET/POST /api/ext/{ext}/…` and `GET/POST /api/nodes/{id}/ext/{ext}/…` (Node `/node/v1/ext/{ext}/…`). The Hub checks browser access before serving assets, including gzip variants. |

Checkpoints retain up to 30 snapshots per thread and source worktree in local `refs/hyperade/checkpoints/`. They do not move branches or update the user's index. Ordinary branch logs are unchanged; commands that enumerate every ref (such as `git log --all`) can find checkpoints and their baseline commits. Each diff uses its saved baseline even if HEAD advances or older refs are pruned. Protected untracked paths are excluded before staging; treat other snapshot objects as private because API redaction does not change Git objects.

Restore first saves a separate `pre_restore` snapshot, uses the target tree's attributes for checkout, and refuses linked paths and collisions with ignored files. Checkpoints require Git's `--attr-source` option for stable diff and checkout behavior. Restore is not a filesystem transaction; interrupted writes can be undone using the safety sequence. Stop other workspace writers before restoring. The cleanup helper takes an explicit thread ID; worktree removal does not guess which threads own shared refs.

### Writable Git

The write implementation lives in `git-ops`; `git-diff` is still read-only. Stage and unstage accept `paths` (up to 200 relative selections, or `"*"` for all eligible changes). Bulk staging skips protected paths. If any selected path is managed by a filter such as LFS, the entire stage request is refused before the index changes. Unstage on an unborn branch removes only the index entry and preserves later working-tree edits.

Discard restores only explicit tracked files from the index without unstaging them, and removes only plain, non-ignored untracked files. With a HEAD, the discard first saves a `pre_discard` checkpoint and returns its `pre_discard_seq`. For a supplied `thread_id`, recover via that thread's existing checkpoint restore route. Otherwise, send `{workspace_id, seq}` to `POST /git/discard/undo`. Like thread restore, undo restores the **workspace snapshot**, not just the selected files, and first saves a separate `pre_restore` snapshot. On unborn HEAD the discard sequence is null. Discard is not transactional; `discard_incomplete` can carry the saved sequence.

Commit reads `message` from stdin and rejects an empty index change with `nothing_to_commit`, except when completing a merge with all conflicts resolved. Commit and merge read missing author identity fields from the direct global Git config, without enabling global config for the write itself. A merge starts from a linked `hyperade/<task-id>` worktree and targets the primary worktree's clean, checked-out branch. If supplied, `target_branch` must match that checkout. A conflicting merge returns `409 merge_conflict` and a bounded `conflicts` list. Only the owning task can abort it from a task worktree; abort from the primary worktree remains available for manual merges. All writes, including undo, are disabled in demo mode and use the same in-process workspace gate as turn/checkpoint writes (`409 thread_busy`); merge and abort check both affected worktrees. This does not lock out independently launched editors, Git processes or agents.

Push and PR creation additionally require an authenticated desktop session on the primary loopback-only listener, targeting its embedded Node. Tunnels, borrowed listeners, forwarded or mobile requests, and peer HTTP requests receive `403 git_remote_local_only` after the bounded request body is read and before any CLI starts. Push accepts a configured remote name and a boolean upstream option; it pins the current branch to the same remote branch without force, mirror, delete or implicit tags. HTTPS authentication/permission denial returns `git_auth_required`; this backend does not prompt or run credential helpers. PR creation requires an existing GitHub CLI login and specifies the head branch to avoid implicit push or fork. PR status checks only the active account on the repository's selected remote host (default `github.com`), always with `gh auth status --no-refresh`. A CLI that lacks the flag fails closed; status never retries in refresh-enabled mode and never returns CLI output. Check the remote state before retrying a write whose receipt was lost.

The Hub stages only an update for the installed edition. For Windows commercial portable builds, both the Hub and the desktop worker independently check the matching commercial ZIP; the worker requires `edition.txt` and no sprite WebPs before replacing the app. If no matching asset exists or the commercial build uses Setup, the Hub reports `manual_update_required` instead of offering a standard package. See [release packages](packaging.md).

The public node probe returns only `ok`, `node_id`, `name`, `protocol_version` (1) and `version` (0.4.1).
The Hub requests **`GET /node/v1/status` with a session MAC** for the node identity, cached adapter details,
extension telemetry and `drop_enabled`. It verifies the paired ID and public key before using the snapshot.
Until then, `GET /api/mesh/state` advertises no remote engines and disables remote Drop; registry adapter
IDs are policy, not evidence of installation. There is no fallback to public health for older agents.

Both node modes use `<data-dir>/drop` for received files and `<data-dir>/artifacts` for preview grants
(relative to the Hub data directory for an embedded node). The standalone CLI accepts explicit overrides.
Both discover Codex, Antigravity ACP and Claude Code in that order, then optional engines independently.
The Hub's explicit Antigravity permission bypass is local to the embedded adapter and is not propagated.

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

This is request authentication, **not** encryption or HTTP response signing. Forward secrecy applies to session keys derived from ephemeral shares, not to payloads on an unprotected transport. Use a protected transport such as Tailscale. [Mesh Auth](../packages/mesh-auth/README.md) needs no external Python package; only Ed25519 selects optional `cryptography` when importable. The stdlib-only curve code is not constant-time and does not promise memory erasure.

## Drop v2: bounded streaming and no overwrite

The receiver accepts sequential chunks at the confirmed offset: **8 MiB** by default, **16 MiB** maximum, **100 GiB** per file. The [Drop engine](../packages/drop-v2/README.md) uses **64 KiB** reads and writes (constant-size streaming memory with respect to file size). The Hub keeps standard **8 MiB** chunks in memory while hashing (avoiding temporary disk writes) and spools larger chunks up to 16 MiB; it signs the session ID, offset, length, and content digest as metadata. The Node Agent hashes bytes while writing the partial file; a mismatch does not advance the committed offset. Clients must bind destination and byte range using either signed metadata mode or signed query-parameter content mode.

`finish` exposes a name only after all declared bytes arrive. On Windows, an anchored handle-based rename does not replace an existing file; path checks reject junctions and other reparse points and verify 8.3 short-name expansion under a pinned parent. On POSIX the engine uses descriptor-relative, no-follow operations and publishes with a hard link that fails on collision, then removes the partial name. A collision gets a new name rather than overwriting the existing destination. Use a trusted local receive directory and apply quotas in the host. Atomic publication is not a power-loss durability guarantee, and a lost response does not undo a published file.

After an interrupted chunk the browser posts `{ "session_id": "…" }` to `/drop/status` (never in the URL), backs off if the receiver is busy, and resumes from the committed offset. After bounded retries, the queue can resume while the tab retains the file and the receiver still has the session. A lost `finish` receipt is not success and does not trigger automatic cancellation.

## Artifact Sandbox: grant a file, never a directory

The [Artifact Sandbox](../packages/artifact-sandbox/README.md) mints expiring bearer URLs for allowed files under trusted roots. The Hub route is `/api/nodes/{node_id}/artifacts/{kind}/{cap_id}`; remote reads go to `/node/v1/artifacts/{kind}/{cap_id}`. The path policy rejects symlinks, reparse points, hard-linked files, and sensitive names, including `state_5.sqlite*`, `.env*` (specifically `.env` and `.env.*`), key files such as `.key`, `.pem` and `.pfx`, `.ssh`, and `nodes.json`. Do not grant roots that contain private data: these rules are not a general secret detector, and link projection is not transcript redaction.

HTML receives a strict, deny-by-default CSP: no connections or form submissions, same-origin frame ancestors only, and allowances for self-contained previews, including inline scripts, eval, and blob scripts. The UI uses `sandbox="allow-scripts"` **without** `allow-same-origin`, plus `referrerpolicy="no-referrer"`. Allow the file only inside that sandbox, not as top-level HTML or inserted into the app DOM. Images have a separate policy (including a restrictive SVG CSP); downloads are attachments. The Hub verifies the remote artifact's raw header pairs before forwarding the allowed security headers, including `nosniff` and `private, no-store`. This is not general network isolation.

## Optional ingress: Cloudflare Access RS256

Keep the Hub on loopback unless you need remote browser access. Tailscale-direct mode checks the actual TCP source against configured CIDRs and checks Host/Origin; it does not add a per-user login for non-loopback clients. Restrict who can reach it at the network layer. Neither ingress mode uses forwarded IP headers for authorization.

The `hub.cloudflare_access` object in the [node registry schema](../packages/protocol/schemas/nodes.schema.json) supports `enabled`, `issuer`, `aud`, and `owner_email`. When enabled, non-loopback requests beyond the health probe must pass the IP/ingress checks and supply a valid `Cf-Access-Jwt-Assertion`. The [verifier](../packages/hub-gateway/hyperade_hub_gateway/access.py) validates RS256 against cached RSA keys from the configured HTTPS issuer, checks `iss`, `aud`, `nbf`, and `exp`, and requires the configured owner email. See [Cloudflare's JWT validation documentation](https://developers.cloudflare.com/cloudflare-one/access-controls/applications/http-apps/authorization-cookie/validating-json/) for the header and signing-key source. Keep the origin off the public internet and put the proxy on an explicitly allowed, trusted non-loopback address; loopback follows the separate local-token policy. Access gates the browser-facing Hub, not Node Agent transport or adapter permissions.
