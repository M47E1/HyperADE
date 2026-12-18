# hyperade-mcp-server

Built-in, zero-dependency Model Context Protocol (MCP) server for the local HyperADE Hub.

## Transports

- **stdio (default)**: newline-delimited UTF-8 JSON-RPC 2.0 on stdin/stdout (logs go strictly to stderr).
  ```bash
  python3 scripts/hyperade.py mcp
  ```
- **Streamable HTTP (optional, loopback only)**: requires an exact `X-HyperADE-Token` header matching the local Hub token and binds strictly to `127.0.0.1`, `::1`, or `localhost`.
  ```bash
  python3 scripts/hyperade.py mcp --http 127.0.0.1:18090
  ```

## Flags

- `--http <host:port>`: serve JSON-RPC on `POST /mcp` (and `POST /`) instead of stdio. Non-loopback bindings are rejected.
- `--host <host>`: loopback host validation option (default `127.0.0.1`).
- `--hub-host <host>` / `--hub-port <port>`: local Hub target (default `127.0.0.1:18089`). Before sending `X-HyperADE-Token`, every connection verifies `GET /api/health` (`X-HyperADE-Nonce` / `X-HyperADE-Proof`) on the pinned socket.
- `--token-file <path>`: optional path to the 64-hex Hub loopback token (defaults to `hyperade_loopback_auth` default path).
- `--allow-spawn`: opt in to exposing and executing `hyperade_spawn_worker` (default: off; calling it without this flag returns `403 forbidden`).

## Tools

1. `hyperade_list_nodes` — sanitized node list from `/api/mesh/state`.
2. `hyperade_list_tasks` — read-only task projection from `/api/tasks`.
3. `hyperade_create_handoff` — prepares a redacted task handoff and optional patch via `/api/handoff/prepare`.
4. `hyperade_apply_handoff` — validates and applies a handoff via `/api/handoff/apply`.
5. `hyperade_request_approval` — creates a Hub external approval and blocks until a human approves or denies it.
6. `hyperade_drop_send` — validates a plain, non-sensitive local file and streams it via Drop v2 (`init` -> `chunk` -> `finish`, or `cancel` on error).
7. `hyperade_spawn_worker` — (`--allow-spawn` only) optionally creates an isolated worktree and starts a turn on a target node/adapter.

## Approval Invariant

`hyperade_request_approval` **never** auto-approves on timeout, disconnect, or Hub outage. If the MCP client disconnects, cancels the request, or the Hub stops, the server requests `POST /api/approvals/external/{id}/cancel` and returns `approved: false`.
