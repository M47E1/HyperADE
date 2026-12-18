# Info Feed (`info-feed`)

Zero-dependency RSS, Atom, and JSON Feed reader module with manual refresh, unread tracking, and a navigation tab badge.

## Features

- **Nav tab** (`Info Feed` / `Feed`) with automatic unread badge polling (`badge_endpoint: "badge"`).
- **Multi-format parsing**: RSS 2.0, Atom 1.0 (namespace-aware), and JSON Feed 1.x using only Python stdlib (`xml.etree.ElementTree`, `json`, `html.parser`).
- **Manual refresh only**: never fetches external URLs on import or Hub startup.
- **Persistent read state**: deduplicates items by SHA-256 of `link or id or title` and keeps up to 500 read hashes atomically in `ctx.data_dir / "read.json"`.
- **Safe parsing**: HTTP(S) only, automatic redirects disabled, up to 16 feeds, 1 MiB per response, strict UTF-8 decoding (rejects NUL bytes, UTF-16/UTF-32 BOMs, and non-UTF-8 `<?xml encoding="..."?>`), XML `<!DOCTYPE` / `<!ENTITY` rejected before parsing, per-feed parse isolation, HTML stripped to plain text, and links restricted to `http:` / `https:`.

## Configuration

Configure via `POST /api/extensions/info-feed/config` (or `#settings/extensions` once the Extensions Hub UI is enabled; see `AGENT_SETUP.md`).

| Key | Type | Required | Default | Notes |
| --- | --- | --- | --- | --- |
| `feed_urls` | `string` | No | - | Newline- or comma-separated HTTP(S) feed URLs (max 16). |
| `max_items` | `number` | No | `30` | Maximum items retained across feeds (1-100). |

## Routes

- `GET badge` -> `{"unread": n, "count": n}`
- `GET items` -> `{"items": [...], "unread": n, "configured": bool, "errors": [...]}`
- `POST refresh` -> fetches configured feeds and returns the updated snapshot
- `POST read` -> body `{"id": "<sha256>"}` or `{"all": true}` -> `{"unread": n, "count": n}`
