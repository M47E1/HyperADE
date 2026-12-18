# Local RAG (`local-rag`)

Zero-dependency HyperADE demo module that queries a local or self-hosted HTTP(S) retrieval service and registers the `@rag` context provider.

## Features

- **Nav tab** (`Local RAG` / `RAG`) with a query box, result limit selector, and snippet list.
- **Context provider** (`@rag` -> `POST context`) normalizing upstream `items`, `results`, `documents`, or `data` lists into `{"items": [{"title", "source", "snippet"}]}` capped at 28 KiB decoded UTF-8 both before and after redaction so Hub stays within the 32 KiB limit.
- **No startup network calls**: requests happen only when you click Search or invoke `@rag`.
- **Safe HTTP handling**: HTTP(S) only, no embedded URL credentials, automatic redirects blocked, proxy environment ignored, 1 MiB response cap, bounded timeout (1-60s), and literal `api_key` masking.

## Configuration

Configure via `POST /api/extensions/local-rag/config` (or `#settings/extensions` once the Extensions Hub UI is enabled; see `AGENT_SETUP.md`).

| Key | Type | Required | Default | Notes |
| --- | --- | --- | --- | --- |
| `endpoint_url` | `url` | Yes | - | POST endpoint returning JSON (for example `http://127.0.0.1:8000/query`). |
| `api_key` | `secret` | No | - | Sent as `Authorization: Bearer <api_key>`. |
| `timeout_sec` | `number` | No | `8` | Request timeout in seconds (1-60). |

## Routes

- `GET status` -> `{"configured": bool, "endpoint_host": "..."}`
- `POST context` -> body `{"query": "...", "workspace_id"?: "...", "max_items"?: 1..100}` -> `{"items": [{"title", "source", "snippet"}]}`
