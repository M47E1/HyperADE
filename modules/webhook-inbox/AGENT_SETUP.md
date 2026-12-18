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
3. Open `#settings/extensions`, confirm trust, and set `signing_secret` to a random high-entropy string.

## Sending a Signed Test Event

Compute `sha256=<hex>` over the exact UTF-8 request body using `signing_secret` and send `POST /api/ext/webhook-inbox/ingest` with `X-Webhook-Signature-256` (or `X-Hub-Signature-256`) plus your Hub authentication header (`X-HyperADE-Token` on loopback).

Optional metadata headers: `X-Webhook-Event` (or `X-GitHub-Event`) and `X-Webhook-Source`.
