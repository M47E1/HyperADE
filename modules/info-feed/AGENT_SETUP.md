# Info Feed — Agent Setup

ID: `info-feed` | Target: `hub` | Slots: `nav_tab` (`badge_endpoint: "badge"`)

## Quick Setup

1. Validate the module:
   ```sh
   python -B -S -X utf8 scripts/hyperade.py ext check modules/info-feed
   ```
2. Install or load directly:
   ```sh
   python -B -S -X utf8 scripts/hyperade.py ext install info-feed
   python -B -S -X utf8 scripts/hyperade.py up --ext-dir modules/info-feed
   ```
3. Confirm trust (required for managed installs), set `feed_urls` (use **Edit feed URLs** in the Feed tab to prepare a multiline list for Settings), and click **Refresh**. Only same-origin 301/302 redirects and same-host HTTP-to-HTTPS upgrades on default ports are supported:
   - CLI (managed install): `python -B -S -X utf8 scripts/hyperade.py ext enable info-feed`
   - Local-owner Hub HTTP API (include `X-HyperADE-Token` on loopback): `POST /api/extensions/info-feed/toggle` with `{"enabled": true, "confirm_trust_sha256": "<sha256>"}`, then `POST /api/extensions/info-feed/config` with a JSON object of settings.
   - Once the Extensions Hub UI is enabled, you can also confirm trust and edit settings at `#settings/extensions`.

## Notes for Customization

- `backend.py` enforces strict UTF-8 decoding (rejecting NUL bytes, UTF-16/UTF-32 BOMs, and non-UTF-8 `<?xml encoding="..."?>` declarations), rejects XML containing `<!DOCTYPE`, `<!ENTITY`, `<!ELEMENT`, or `<!ATTLIST`, isolates per-feed errors during refresh, and caps each feed response at 1 MiB.
- Read-state hashes are stored in `read.json` inside `ctx.data_dir` via atomic exclusive-create temp write + `os.replace`.
- Use text nodes for untrusted content and validate external link URLs with `new URL(...)` before setting `href`.
