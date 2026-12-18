# OpenAI-Compatible Compute — Agent Setup

ID: `openai-compute` | Target: `hub` | Slots: `fleet_compute_card`, `topology_node_card`

## Quick Setup

1. Validate the module:
   ```sh
   python -B -S -X utf8 scripts/hyperade.py ext check modules/openai-compute
   ```
2. Install or load directly:
   ```sh
   python -B -S -X utf8 scripts/hyperade.py ext install openai-compute
   python -B -S -X utf8 scripts/hyperade.py up --ext-dir modules/openai-compute
   ```
3. Confirm trust (required for managed installs) and set `base_url` (for example `http://127.0.0.1:11434/v1` for Ollama) plus optional `api_key`:
   - CLI (managed install): `python -B -S -X utf8 scripts/hyperade.py ext enable openai-compute`
   - Local-owner Hub HTTP API (include `X-HyperADE-Token` on loopback): `POST /api/extensions/openai-compute/toggle` with `{"enabled": true, "confirm_trust_sha256": "<sha256>"}`, then `POST /api/extensions/openai-compute/config` with a JSON object of settings.
   - Once the Extensions Hub UI is enabled, you can also confirm trust and edit settings at `#settings/extensions`.

## Notes for Customization

- `POST probe` requests `GET <base_url>/models` and expects OpenAI-style `{"data": [{"id": "..."}]}`.
- Changing `base_url`, `api_key`, `provider_label`, or `timeout_sec` invalidates the cached probe snapshot automatically on the next `GET models`, and stale in-flight probes cannot overwrite newer results.
- `models` is returned as a deduplicated list of up to 200 model ID strings.
