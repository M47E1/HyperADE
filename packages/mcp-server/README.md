# hyperade-mcp-server

Built-in, zero-dependency Model Context Protocol (MCP) server for the local HyperADE Hub. The server's build version is independent of the negotiated MCP protocol version.

## Transports

- **stdio (default)**: newline-delimited UTF-8 JSON-RPC 2.0 on stdin/stdout (logs go strictly to stderr).
  ```bash
  python3 scripts/hyperade.py mcp
  ```
- **Streamable HTTP (optional, loopback only)**: requires an exact `X-HyperADE-Token` header matching the local Hub token and binds strictly to `127.0.0.1`, `::1`, or `localhost`.
  ```bash
  python3 scripts/hyperade.py mcp --http 127.0.0.1:18092
  ```

## Flags

- `--http <host:port>`: serve JSON-RPC on `POST /mcp` (and `POST /`) instead of stdio. Non-loopback bindings are rejected.
- `--hub-host <host>` / `--hub-port <port>`: local Hub target (default `127.0.0.1:18089`). Before sending `X-HyperADE-Token`, every connection verifies `GET /api/health` (`X-HyperADE-Nonce` / `X-HyperADE-Proof`) on the pinned socket.
- `--token-file <path>`: optional path to the 64-hex Hub loopback token (defaults to `hyperade_loopback_auth` default path).
- `--allow-spawn`: opt in to exposing and executing `hyperade_spawn_worker` (default: off; calling it without this flag returns `403 forbidden`).
- `--room-only` / `--room-token-file <path>`: use [isolated Room mode](#room-tools-stdio-only) with a Hub-issued seat token file. This is not the Hub's `--token-file`.

## Tools

General server (not `--room-only`):

1. `hyperade_list_nodes` — sanitized node list from `/api/mesh/state`.
2. `hyperade_list_tasks` — read-only task projection from `/api/tasks`.
3. `hyperade_create_handoff` — prepares a redacted task handoff and optional patch via `/api/handoff/prepare`.
4. `hyperade_apply_handoff` — validates and applies a handoff via `/api/handoff/apply`.
5. `hyperade_request_approval` — creates a Hub external approval and blocks until a human approves or denies it.
6. `hyperade_drop_send` — validates a plain, non-sensitive local file and streams it via Drop v2 (`init` -> `chunk` -> `finish`, or `cancel` on error).
7. `hyperade_spawn_worker` — (`--allow-spawn` only) optionally creates an isolated worktree and starts a turn on a target node/adapter.

## Room tools (stdio only)

On supported Room turns, the `claude-code` and `codex` adapters supply temporary
MCP configuration without writing to the user's CLI settings. The launcher
starts the server with a **file path**, never the token value. For example,
given the private file for the current seat:

```sh
python3 scripts/hyperade.py mcp --room-only --room-token-file /path/to/seat.token
```

This command does not issue a token or select a seat. Do not use `--http` or
`--allow-spawn`. In `--room-only` mode, `tools/list` exposes only the Room tools;
the general tools above are unavailable.

| Tool | Purpose |
| --- | --- |
| `hyperade_room_peers` | List peers visible to this seat. |
| `hyperade_room_send` | Send a room message. |
| `hyperade_room_wait` | Wait for a reply within the room's wait limits. |
| `hyperade_room_read` | Read a page of the message identified by `msg_id`. Both `offset` and `limit` count Unicode code points, not bytes. |
| `hyperade_room_work` | Inspect or update work assigned in the room. |

All five return JSON **objects** in `structuredContent`. For example, peers
returns `{"peers": [...]}`, not a bare array.

On requests to the Hub, `X-HyperADE-Seat-Epoch` identifies the current seat
binding and `X-HyperADE-Room-Epoch` the current room generation. These are
HTTP headers on the **server-to-Hub** hop, not stdio tool arguments. The Hub
checks them against the token binding and rejects stale requests. After a
rebind, use the new turn's configuration rather than retrying an old token.
See [Room MCP](../../docs/architecture.md#room-mcp) for question budgets and
wait-cycle detection.

## Approval Invariant

`hyperade_request_approval` **never** auto-approves on timeout, disconnect, or Hub outage. If the MCP client disconnects, cancels the request, or the Hub stops, the server requests `POST /api/approvals/external/{id}/cancel` and returns `approved: false`.
