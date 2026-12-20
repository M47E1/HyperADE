# API Connector — Agent Setup

ID: `api-connector` | Target: `hub` | Slots: `nav_tab`

## Quick Setup

1. Validate the module:
   ```sh
   python -B -S -X utf8 scripts/hyperade.py ext check modules/api-connector
   ```
   Expect only `network_import` warnings and no errors: the module uses the Python standard library for HTTPS requests to the API base URL you configure.
2. Choose one:
   - Managed install: `python -B -S -X utf8 scripts/hyperade.py ext install api-connector`.
   - Development only, from reviewed source: `python -B -S -X utf8 scripts/hyperade.py up --ext-dir modules/api-connector`.
3. Confirm trust (required for managed installs) and configure `base_url` (plus optional `api_key`, `auth_header`, `auth_prefix`, and `default_path`):
   - CLI: after reviewing the installed directory hash and warnings, run `python -B -S -X utf8 scripts/hyperade.py ext enable api-connector --accept-warnings`.
   - Local-owner Hub API (include `X-HyperADE-Token` on loopback): `POST /api/extensions/api-connector/toggle` with `{"enabled": true, "confirm_trust_sha256": "<sha256>", "accept_warnings": true}`, then `POST /api/extensions/api-connector/config` with a JSON object of settings.
   - UI: review the scan, confirm trust and edit settings at `#settings/extensions`.

## Using as a Blank Starter

Replace the generic `POST request` route or add domain-specific routes in `backend.py` while keeping `_validate_path`, `_validate_auth`, `_NoRedirect`, and bounded reads intact. Keep `ui/index.js` free of `innerHTML` and prefer `textContent` with HyperADE CSS tokens.
