# HyperADE protocol

Shared wire shapes and constants. Python 3.10+ uses only the standard library.
The TypeScript entry has no imports or runtime dependencies. This package does not
implement network transport, authentication, pairing, or file writes.

## Try it from the repository root

Use the host's Python 3.10.11. No installation is needed:

```powershell
$env:PYTHONPATH = "packages/protocol"
@'
from hyperade_protocol import decode_json, encode_json, validate_turn_request

wire = encode_json({"prompt": "Hello"})
print(validate_turn_request(decode_json(wire)))
'@ | python -B -X utf8 -
python -B -X utf8 -m unittest discover -s packages/protocol/tests -v
```

Use the matching TypeScript exports directly from `ts/index.ts`, for example
`import { EVENT_TYPES, type AgentEvent } from "./packages/protocol/ts/index.ts"`
from the repository root. Types are not runtime validators.

## Wire conventions

- **JSON:** `encode_json` returns UTF-8 bytes. `decode_json` accepts bytes or text,
  with a 1 MiB default UTF-8 budget (override with `max_bytes`), and rejects
  duplicate keys and non-finite numbers. Validators return valid input
  unchanged or raise `ValueError`. No defaults are inserted.
- **Nodes:** `schemas/nodes.schema.json` describes the registry. The shared
  constants provide defaults for `listen`, `allowed_cidrs`, and `icon`. If
  supplied, `cloudflare_access` must contain all four fields. Python also checks
  IP/CIDR semantics and duplicate node IDs.
- **Events and turns:** `schemas/events.schema.json` describes each SSE JSON
  envelope. Send an integer `seq` and a UTC `ts` ending in `Z`, with optional
  fractional seconds. Only `heartbeat`, `mesh.updated`, `mesh.peer_paired`,
  `system.update_available`, `system.update_progress`, `drop.clip_added`, and
  `drop.outbox_updated` may omit `thread_id`. Clip replay carries metadata only.
  A turn body is `{prompt, thread_id?}`; the caller supplies node/adapter routing
  separately.
- **Structured replies:** Keep `message.text` for plain clients. Optional `blocks`
  (256 KiB serialized UTF-8 per message) carry text, thinking, tool calls, and
  file changes; `meta` contains optional turn measurements. For `turn.block`,
  append in order or upsert a tool by `call_id` within the indicated `turn_id`.
  Tool output is redacted and limited to 64 KiB UTF-8. Do not concatenate
  `turn.delta` and text blocks: they describe the same reply. `turn.metrics`
  and `turn.checkpoint` are registered thread events.
  Hubs opt in to all five Wave 1B events with `X-HyperADE-Event-Version: 1b`
  on the node SSE request. Missing or unknown versions receive only legacy
  events, keeping the original replay sequence numbers (gaps are valid).
- **Drop v2:** Use the operation-specific `$defs` in `schemas/drop.schema.json`
  (e.g. `#/$defs/initRequest`). Init accepts 1 byte through 100 GiB. Chunks
  default to 8 MiB, with a 16 MiB cap. Finish and cancel take `{session_id}`;
  finish returns a receipt with positive Unix seconds in `saved_at`, and
  cancel returns `{ok}`.
- **Mesh:** Use the operation-specific `$defs` in `schemas/mesh.schema.json`.
  Peer descriptors use `id`. Pairing exchanges Ed25519 public keys; the
  six-digit string `code` preserves leading zeros. The response has `paired`
  and may include `local` (identity only), `peer`, and `error`.
  For 1-RTT, ClientHello carries `initiator`, `responder`, digit-string
  `timestamp`, `nonce`, `ephemeral`, and `signature`; ServerHello
  carries only `ephemeral`, `ttl_seconds`, and `signature`.
  `HEADERS.session_id` and `HEADERS.mac`
  are the header names for authenticated session traffic.

Enable JSON Schema `format` assertion to validate calendar dates and IP addresses.
Schemas check representation, not cryptographic validity.
