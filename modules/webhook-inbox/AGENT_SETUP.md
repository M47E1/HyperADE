# Webhook Inbox — Agent Setup

ID: `webhook-inbox` | Target: `hub` | Slots: `nav_tab` (`badge_endpoint: "badge"`), `topology_header_widget`

## Quick Setup

1. Validate the module:
   ```sh
   python -B -S -X utf8 scripts/hyperade.py ext check modules/webhook-inbox
   ```
2. Install or load directly:
   ```sh
   python -B -S -X utf8 scripts/hyperade.py ext install webhook-inbox
   python -B -S -X utf8 scripts/hyperade.py up --ext-dir modules/webhook-inbox
   ```
3. Confirm trust (required for managed installs) and set `signing_secret` to a random high-entropy string:
   - CLI (managed install): `python -B -S -X utf8 scripts/hyperade.py ext enable webhook-inbox`
   - Local-owner Hub HTTP API (include `X-HyperADE-Token` on loopback): `POST /api/extensions/webhook-inbox/toggle` with `{"enabled": true, "confirm_trust_sha256": "<sha256>"}`, then `POST /api/extensions/webhook-inbox/config` with a JSON object of settings.
   - Once the Extensions Hub UI is enabled, you can also confirm trust and edit settings at `#settings/extensions`.

## Sending a Signed Test Event

Compute `sha256=<hex>` over the exact UTF-8 request body using `signing_secret` and send `POST /api/ext/webhook-inbox/ingest` with `X-Webhook-Signature-256` (or `X-Hub-Signature-256`) plus your Hub authentication header (`X-HyperADE-Token` on loopback). If both headers are sent, both must be valid and match; missing, empty, malformed (including comma-folded), or conflicting headers are rejected (`401`). Same-name duplicate headers are collapsed to the first value by the extension runtime before dispatch.

Optional metadata headers: `X-Webhook-Event` (or `X-GitHub-Event`) and `X-Webhook-Source`.
