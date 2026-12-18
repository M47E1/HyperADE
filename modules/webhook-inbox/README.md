# Webhook Inbox (`webhook-inbox`)

Zero-dependency inbound webhook inbox with HMAC-SHA256 verification, a bounded in-memory ring buffer, a navigation badge, and a compact topology header counter.

## Features

- **Fail-closed verification**: returns `503 webhook_secret_not_configured` until `signing_secret` is configured; never accepts unsigned payloads.
- **HMAC-SHA256 check**: verifies `X-Hub-Signature-256` and/or `X-Webhook-Signature-256` (`sha256=<64-hex>`) against the exact raw request bytes via `hmac.compare_digest`; rejects missing, empty, malformed (including comma-folded), or conflicting headers when both are supplied (same-name duplicate headers are collapsed to the first value by `ExtensionHeaders` before dispatch).
- **Bounded & thread-safe**: rejects payloads larger than `64 KiB` (`413`), keeps up to 100 events in a `collections.deque`, truncates payload previews to `2 KiB`, and guards state with `threading.Lock`.
- **Zero outbound network imports**: passes `hyperade ext check` with zero errors and zero warnings.

## Authentication Note

All `/api/ext/webhook-inbox/*` routes sit behind HyperADE Hub's normal owner authentication (loopback token `X-HyperADE-Token`, browser session cookie, or configured Cloudflare Access JWT). External webhook providers should forward through an authenticated local/Tailscale relay or Cloudflare Access service token, in addition to signing the request body with `signing_secret`.

## Configuration

Configure via `POST /api/extensions/webhook-inbox/config` (or `#settings/extensions` once the Extensions Hub UI is enabled; see `AGENT_SETUP.md`).

| Key | Type | Required | Default | Notes |
| --- | --- | --- | --- | --- |
| `signing_secret` | `secret` | Yes | - | Shared secret used to compute `sha256=<hex>`. |
| `max_events` | `number` | No | `100` | Ring buffer cap (1-100). |

## Routes

- `GET badge` -> `{"unread": n, "count": n}`
- `GET events` -> `{"configured": bool, "unread": n, "events": [...]}` (newest first)
- `POST ingest` -> verifies HMAC over raw bytes -> `202 {"accepted": true, "id": "..."}`
- `POST read` -> body `{"id": "..."}` or `{"all": true}` -> `{"unread": n, "count": n}`
- `POST clear` -> clears the buffer -> `{"unread": 0, "count": 0}`
