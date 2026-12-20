# Local RAG — Agent Setup

ID: `local-rag` | Target: `hub` | Slots: `nav_tab` | Trigger: `@rag`

## Quick Setup

1. Run static validation:
   ```sh
   python -B -S -X utf8 scripts/hyperade.py ext check modules/local-rag
   ```
   Expect only `network_import` warnings and no errors: the module uses the Python standard library for HTTPS requests to the retrieval endpoint you configure.
2. Choose one:
   - Managed install: `python -B -S -X utf8 scripts/hyperade.py ext install local-rag`.
   - Development only, from reviewed source: `python -B -S -X utf8 scripts/hyperade.py up --ext-dir modules/local-rag`.
3. Confirm trust (required for managed installs) and configure `endpoint_url` (plus optional `api_key` and `timeout_sec`):
   - CLI: after reviewing the installed directory hash and warnings, run `python -B -S -X utf8 scripts/hyperade.py ext enable local-rag --accept-warnings`.
   - Local-owner Hub API (include `X-HyperADE-Token` on loopback): `POST /api/extensions/local-rag/toggle` with `{"enabled": true, "confirm_trust_sha256": "<sha256>", "accept_warnings": true}`, then `POST /api/extensions/local-rag/config` with a JSON object of settings.
   - UI: review the scan, confirm trust and edit settings at `#settings/extensions`.

## Upstream Contract

`backend.py` sends `POST <endpoint_url>` with JSON:

```json
{"query": "how does pairing work", "max_items": 8, "workspace_id": "optional"}
```

Return JSON containing a list under `items`, `results`, `documents`, or `data` (or a top-level list). Each object is mapped from `title`/`name`/`heading`/`id`, `source`/`path`/`file`/`uri`/`url`, and `snippet`/`text`/`content`/`chunk`/`body`.

## Notes for Customization

- Keep responses within the 32 KiB decoded UTF-8 context budget (enforced at 28 KiB both before and after redaction so Hub stays within 32 KiB).
- Note that Hub's `context_provider` wrapper converts non-2xx responses from `POST context` into `502 invalid_context_response`; check `GET status` to detect unconfigured state.
- Do not add third-party imports or `innerHTML` in `ui/index.js`.
