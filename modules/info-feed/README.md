# Info Feed (`info-feed`)

Zero-dependency RSS, Atom, and JSON Feed reader module with manual refresh, unread tracking, and a navigation tab badge.

## Features

- **Nav tab** (`Info Feed` / `Feed`) with automatic unread badge polling (`badge_endpoint: "badge"`).
- **Multi-format parsing**: RSS 2.0, Atom 1.0 (namespace-aware), and JSON Feed 1.x using only Python stdlib (`xml.etree.ElementTree`, `json`, `html.parser`).
- **Manual refresh only**: never fetches external URLs on import or Hub startup.
- **Fair merge**: feeds take turns in source order, skipping duplicate items without spending a turn. When fewer slots than feeds are available, the starting feed rotates on refresh.
- **Persistent read state**: deduplicates items by SHA-256 of `link or id or title` and keeps up to 500 read hashes atomically in `ctx.data_dir / "read.json"`.
- **Bounded redirects**: up to three 301/302 hops within the same origin or from HTTP port 80 to HTTPS port 443 on the same host. The connection address is pinned across hops; HTTPS still verifies the hostname.
- **Safe parsing**: HTTP(S) only, up to 16 feeds, 1 MiB per response, strict UTF-8 decoding (rejects NUL bytes, UTF-16/UTF-32 BOMs, and non-UTF-8 `<?xml encoding="..."?>`), XML `<!DOCTYPE` / `<!ENTITY` rejected before parsing, per-feed parse isolation, HTML stripped to plain text, and links restricted to `http:` / `https:`.

## Configuration

In **Info Feed → Edit feed URLs**, paste a list or type one URL per line. **Copy for Settings** removes duplicates and converts the list to a single line without fetching anything. Paste into **Settings → Extensions → Info Feed → Feed URLs**, save, then click **Refresh**. The editor is a draft, not a second settings store. Owners can also configure via `POST /api/extensions/info-feed/config`.

| Key | Type | Required | Default | Notes |
| --- | --- | --- | --- | --- |
| `feed_urls` | `string` | No | - | Newline- or comma-separated HTTP(S) feed URLs (max 16). |
| `max_items` | `number` | No | `30` | Maximum items retained across feeds (1-100). |

## Routes

- `GET badge` -> `{"unread": n, "count": n}`
- `GET items` -> `{"items": [...], "unread": n, "configured": bool, "errors": [...]}`
- `POST refresh` -> fetches configured feeds and returns the updated snapshot
- `POST read` -> body `{"id": "<sha256>"}` or `{"all": true}` -> `{"unread": n, "count": n}`. A failed save returns 500 `read_state_save_failed` and leaves the previous state intact.
