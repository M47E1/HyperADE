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
3. Open `#settings/extensions`, confirm trust, and set `base_url` (for example `http://127.0.0.1:11434/v1` for Ollama) plus optional `api_key`.

## Notes for Customization

- `POST probe` requests `GET <base_url>/models` and expects OpenAI-style `{"data": [{"id": "..."}]}`.
- Changing `base_url` invalidates the cached probe snapshot automatically on the next `GET models`.
- `models` is returned as a deduplicated list of up to 200 model ID strings.
