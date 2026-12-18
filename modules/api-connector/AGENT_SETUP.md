# API Connector — Agent Setup

ID: `api-connector` | Target: `hub` | Slots: `nav_tab`

## Quick Setup

1. Validate the module:
   ```sh
   python -B -S -X utf8 scripts/hyperade.py ext check modules/api-connector
   ```
2. Install or load directly:
   ```sh
   python -B -S -X utf8 scripts/hyperade.py ext install api-connector
   python -B -S -X utf8 scripts/hyperade.py up --ext-dir modules/api-connector
   ```
3. Open `#settings/extensions`, confirm trust, and set `base_url` (plus optional `api_key`, `auth_header`, `auth_prefix`, and `default_path`).

## Using as a Blank Starter

Replace the generic `POST request` route or add domain-specific routes in `backend.py` while keeping `_validate_path`, `_validate_auth`, `_NoRedirect`, and bounded reads intact. Keep `ui/index.js` free of `innerHTML` and prefer `textContent` with HyperADE CSS tokens.
