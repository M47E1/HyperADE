# API Connector (`api-connector`)

Zero-dependency starter module for wiring an external or local HTTP(S) REST API with masked secret storage and an interactive `GET` / `POST` tester.

## Features

- **Nav tab** (`API Connector` / `API`) with method selector (`GET` / `POST`), relative path input, optional JSON body editor, and formatted response preview.
- **Strict origin & path confinement**: accepts only `GET` or `POST` and relative paths starting with a single `/` (rejects leading/trailing whitespace, `//`, `..`, backslashes, `#`, control characters, invalid `%` escapes, double-encoding `%25`, and encoded traversal in path and query), and disables automatic redirects so secrets never cross hosts.
- **Header hygiene**: rejects unstripped, control-character, hop-by-hop, framing, and spoofing `auth_header` names (`Host`, `Connection`, `Transfer-Encoding`, `Cookie`, `X-Forwarded-*`, `X-HyperADE-*`, etc.) as well as control characters in `auth_prefix` or `api_key`.
- **Bounded payloads**: request body capped at `64 KiB`, response preview capped at `256 KiB`, bounded timeout (1-60s), and `api_key` masking across `content_type`, decoded JSON keys/values (pretty-printed server-side and rendered as plain text), and plain/escaped response text.

## Configuration

Configure via `POST /api/extensions/api-connector/config` (or `#settings/extensions` once the Extensions Hub UI is enabled; see `AGENT_SETUP.md`).

| Key | Type | Required | Default | Notes |
| --- | --- | --- | --- | --- |
| `base_url` | `url` | Yes | - | HTTP(S) base URL without query string (e.g. `https://api.example.com`). |
| `api_key` | `secret` | No | - | Optional API secret. |
| `auth_header` | `string` | No | `Authorization` | Header name carrying `api_key`. |
| `auth_prefix` | `string` | No | `Bearer ` | Prefix prepended to `api_key` (may be empty). |
| `default_path` | `string` | No | `/health` | Default relative path in the tester. |
| `timeout_sec` | `number` | No | `8` | Request timeout in seconds (1-60). |

## Routes

- `GET info` -> `{"configured": bool, "base_url": "<host>", "default_path": "/..."}`
- `POST request` -> body `{"method": "GET"|"POST", "path": "/...", "body"?: ...}` -> `{"status": int, "ok": bool, "content_type": str, "body": str}`
