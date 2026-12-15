# HyperADE v0.1 architecture and security model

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

- [**`node-agent`**](../packages/node-agent/README.md) owns adapter calls, node-wide events, incoming Drop files, and artifact grants. Run it as an HTTP service (default `127.0.0.1:18090`) or embed `NodeApp` with no listener. Its CLI runs a node, not a browser-facing Hub.
- [**`hub-gateway`**](../packages/hub-gateway/README.md) serves the UI and API on one origin (default `127.0.0.1:18089`). It can embed the local `NodeApp`, fall back to a lightweight host, and proxy authenticated requests to other machines' Node Agents. The roles are symmetric across machines: either can run its own Hub and serve its own Node Agent. There is no automatic Hub election, Hub-to-Hub replication, or reverse grant from a one-way pairing.
- **Events:** The Node Agent streams `GET /node/v1/events?since=N`. The Hub collects local and remote events and gives them a single sequence for `GET /api/events?since=N` (also accepts `Last-Event-ID`). Replay is bounded and in memory. An out-of-window Hub cursor gets `409`; refresh the affected views and reconnect without the old cursor. LIVE DEMO uses simulated nodes instead of real routes and resets the Hub event stream on a mode switch.

| Surface | v0.1 routes |
| --- | --- |
| Hub bootstrap | `GET /api/health`, `POST /api/browser/ticket` |
| Hub discovery and pairing | `GET /api/mesh/state`, `GET /api/mesh/discover`, `POST /api/mesh/pair` |
| Node bootstrap | `GET /node/v1/health`, `POST /node/v1/pair`, `POST /node/v1/handshake` |
| Agent dispatch | Hub `/api/nodes/{id}/agents/{adapter}/…` maps to Node `/node/v1/agents/{adapter}/…`; see the [Web UI route table](../packages/web-ui/README.md) for method and suffix details |
| Drop and artifacts | Add to `/api/nodes/{id}` on the Hub or `/node/v1` on the Node Agent: `POST /drop/init`, `/drop/chunk`, `/drop/finish`, `/drop/cancel`; `GET /drop/recent` and `/artifacts/{kind}/{cap_id}` |

## Local anti-hijack: prove the listener before sending credentials

[Loopback Auth](../packages/loopback-auth/README.md) stores a 64-hex-character token under a restricted Windows DACL or in an owner-only POSIX `0600` file. For instance, the Windows default is `%LOCALAPPDATA%\HyperADE\loopback.token`. The client sends a fresh `X-HyperADE-Nonce` to `GET /api/health`. The Hub returns one `X-HyperADE-Proof`: HMAC-SHA256 keyed by the ASCII token over `hyperade-health:` followed by the nonce. The token itself is not sent in the probe. Finding an HTTP listener on the expected port is not proof of identity.

The browser helper requests a ticket on the **same verified HTTP connection** and will not reconnect after the proof. The Hub redeems that single-use, 30-second ticket for an `HttpOnly`, `SameSite=Strict` cookie and redirects to a clean URL. Keep both token and ticket out of logs. The [Windows shell](../packages/desktop-shell-win/README.md) uses the same verified probe connection to exchange a one-use browser ticket before WebView2 navigates to the Hub, rather than injecting durable tokens into generic WebView requests. That startup check does **not** bind each subsequent WebView2 connection to the probe socket, and the protocol is not protection against token theft or a live relay.

The shell starts its own backend inside a Windows **Job Object** (`JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`) with `--parent-stdin` and an unnamed stdin pipe, or reuses a Hub that proves its identity. Closing the pipe on shell exit lets a shell-owned Hub shut down cleanly on EOF, and closing the Job handle guarantees the OS reaps any remaining child processes even if the shell crashes. A reused external Hub is not placed in the Job and is not stopped. The standalone Node Agent also exposes `--parent-stdin` for embedding hosts that use the same EOF convention.

## Mesh: authenticate once, then MAC each request

1. **Pair on a protected hop.** Tailscale discovery yields candidates, not trusted nodes. A one-time six-digit code expires after 60 seconds or five failed attempts. The peers exchange Ed25519 public descriptors; confirm keys out of band. On a non-loopback pairing request the Node Agent checks the advertised peer IP against the TCP source. Keep the identity key and peer registry private; an existing node ID on the Node Agent is not silently re-pinned.
2. **Establish a session in 1 RTT.** The initiator and responder sign their hellos with pinned [Ed25519 (RFC 8032)](https://www.rfc-editor.org/rfc/rfc8032.html) identities. Fresh ephemeral [X25519 (RFC 7748)](https://www.rfc-editor.org/rfc/rfc7748.html) shares and transcript-bound HKDF-SHA256 derive a session ID and key. Separate initiator-to-responder and responder-to-initiator HMAC-SHA256 keys prevent a MAC for one direction from being used in the other. The responder confirms that the initiator has the session key when it sees the first valid MAC. Sessions default to 30 minutes and can expire or be evicted earlier if revoked or at capacity.
3. **Bind the request.** The MAC covers session ID, method, exact raw path and query, timestamp, nonce, and the selected payload digest. Handshake and request verifiers check a default ±60-second wall-clock window and reject replayed nonces. Replay state is in memory and bounded; when the live nonce cache fills it rejects new nonces, rather than dropping still-live entries. Ordinary node requests also accept the paired Ed25519 signature path, but invalid session auth is never retried as Ed25519. Drop chunks require a session MAC.

This is request authentication, **not** encryption or HTTP response signing. Forward secrecy applies to session keys derived from ephemeral shares, not to payloads on an unprotected transport. Use a protected transport such as Tailscale. [Mesh Auth](../packages/mesh-auth/README.md) needs no external Python package; only Ed25519 selects optional `cryptography` when importable. The stdlib-only curve code is not constant-time and does not promise memory erasure.

## Drop v2: bounded streaming and no overwrite

The receiver accepts sequential chunks at the confirmed offset: **8 MiB** by default, **16 MiB** maximum, **100 GiB** per file. The [Drop engine](../packages/drop-v2/README.md) uses **64 KiB** reads and writes (constant-size streaming memory with respect to file size). The Hub keeps standard **8 MiB** chunks in memory while hashing (avoiding temporary disk writes) and spools larger chunks up to 16 MiB; it signs the session ID, offset, length, and content digest as metadata. The Node Agent hashes bytes while writing the partial file; a mismatch does not advance the committed offset. Clients must bind destination and byte range using either signed metadata mode or signed query-parameter content mode.

`finish` exposes a name only after all declared bytes arrive. On Windows, an anchored handle-based rename does not replace an existing file; path checks reject junctions and other reparse points and verify 8.3 short-name expansion under a pinned parent. On POSIX the engine uses descriptor-relative, no-follow operations and publishes with a hard link that fails on collision, then removes the partial name. A collision gets a new name rather than overwriting the existing destination. Use a trusted local receive directory and apply quotas in the host. Atomic publication is not a power-loss durability guarantee, and a lost response does not undo a published file.

## Artifact Sandbox: grant a file, never a directory

The [Artifact Sandbox](../packages/artifact-sandbox/README.md) mints expiring bearer URLs for allowed files under trusted roots. The Hub route is `/api/nodes/{node_id}/artifacts/{kind}/{cap_id}`; remote reads go to `/node/v1/artifacts/{kind}/{cap_id}`. The path policy rejects symlinks, reparse points, hard-linked files, and sensitive names, including `state_5.sqlite*`, `.env*` (specifically `.env` and `.env.*`), key files such as `.key`, `.pem` and `.pfx`, `.ssh`, and `nodes.json`. Do not grant roots that contain private data: these rules are not a general secret detector, and link projection is not transcript redaction.

HTML receives a strict, deny-by-default CSP: no connections or form submissions, same-origin frame ancestors only, and allowances for self-contained previews, including inline scripts, eval, and blob scripts. The UI uses `sandbox="allow-scripts"` **without** `allow-same-origin`, plus `referrerpolicy="no-referrer"`. Allow the file only inside that sandbox, not as top-level HTML or inserted into the app DOM. Images have a separate policy (including a restrictive SVG CSP); downloads are attachments. The Hub verifies the remote artifact's raw header pairs before forwarding the allowed security headers, including `nosniff` and `private, no-store`. This is not general network isolation.

## Optional ingress: Cloudflare Access RS256

Keep the Hub on loopback unless you need remote browser access. Tailscale-direct mode checks the actual TCP source against configured CIDRs and checks Host/Origin; it does not add a per-user login for non-loopback clients. Restrict who can reach it at the network layer. Neither ingress mode uses forwarded IP headers for authorization.

The `hub.cloudflare_access` object in the [node registry schema](../packages/protocol/schemas/nodes.schema.json) supports `enabled`, `issuer`, `aud`, and `owner_email`. When enabled, non-loopback requests beyond the health probe must pass the IP/ingress checks and supply a valid `Cf-Access-Jwt-Assertion`. The [verifier](../packages/hub-gateway/hyperade_hub_gateway/access.py) validates RS256 against cached RSA keys from the configured HTTPS issuer, checks `iss`, `aud`, `nbf`, and `exp`, and requires the configured owner email. See [Cloudflare's JWT validation documentation](https://developers.cloudflare.com/cloudflare-one/access-controls/applications/http-apps/authorization-cookie/validating-json/) for the header and signing-key source. Keep the origin off the public internet and put the proxy on an explicitly allowed, trusted non-loopback address; loopback follows the separate local-token policy. Access gates the browser-facing Hub, not Node Agent transport or adapter permissions.
