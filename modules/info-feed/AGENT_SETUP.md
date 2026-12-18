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
3. Open `#settings/extensions`, confirm trust, set `feed_urls` (canonical URLs, since redirects are disabled), and click **Refresh** in the Feed tab.

## Notes for Customization

- `backend.py` rejects XML containing `<!DOCTYPE`, `<!ENTITY`, `<!ELEMENT`, or `<!ATTLIST` and caps each feed response at 1 MiB.
- Read-state hashes are stored in `read.json` inside `ctx.data_dir` via atomic exclusive-create temp write + `os.replace`.
- Keep all DOM rendering free of `innerHTML` and validate external link URLs with `new URL(...)` before setting `href`.
