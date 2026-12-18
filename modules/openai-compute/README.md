# OpenAI-Compatible Compute (`openai-compute`)

Zero-dependency module that probes an OpenAI-compatible `/models` endpoint (such as Ollama, LM Studio, vLLM, or a hosted API) and displays model availability in HyperADE compute and topology cards.

## Features

- **Two UI slots**: `fleet_compute_card` (`OpenAI-Compatible`) and compact `topology_node_card` (`Local LLM`), kept in sync after probing.
- **On-demand probing**: never calls external endpoints on startup or page load; `GET models` returns cached state and `POST probe` queries `<base_url>/models`.
- **Safe HTTP handling**: HTTP(S) only, no embedded credentials, redirects disabled, 1 MiB response cap, up to 200 model IDs, bounded timeout (1-60s), and literal `api_key` masking.

## Configuration

Configure via `POST /api/extensions/openai-compute/config` (or `#settings/extensions` once the Extensions Hub UI is enabled; see `AGENT_SETUP.md`).

| Key | Type | Required | Default | Notes |
| --- | --- | --- | --- | --- |
| `base_url` | `url` | Yes | - | Base URL without trailing `/models` (for example `http://127.0.0.1:11434/v1`). |
| `api_key` | `secret` | No | - | Sent as `Authorization: Bearer <api_key>`. |
| `provider_label` | `string` | No | `Local / OpenAI API` | Card heading label. |
| `timeout_sec` | `number` | No | `5` | Probe timeout in seconds (1-60). |

## Routes

- `GET models` -> cached `{"configured", "label", "host", "checked", "online", "latency_ms", "models", "model_count", "error"}`
- `POST probe` -> probes `<base_url>/models` and returns the refreshed snapshot (`200` online, `502` upstream failure, `503` unconfigured)
