# Model Gateway (`model-gateway`)

Use one local Hub URL for OpenAI-compatible model listing and chat completions (JSON or buffered SSE). Save multiple channels and switch manually. There is no automatic fallback: a failed request never sends the conversation to a second provider.

Forwarding starts **off**. Importing the module, opening its tab, saving settings and selecting a channel do not open a listener, probe a provider or perform DNS lookups. Enabling the extension is separate from turning on forwarding.

## Local access

All five routes use the existing `/api/ext/model-gateway/` prefix. Use the primary loopback Hub with its owner session or verified Hub token. The Hub must supply `direct_loopback_owner=True` on the request. Missing or false flags, including on older Hubs, are rejected with `403`. Do not expose the Hub through a relay.

**Management requests must omit `Authorization`.** The `config` and `active` routes reject any such header with `403`, even for the owner. A Bearer token alone cannot authenticate to the Hub. No client headers or query parameters are relayed to a provider.

| Method | Relative path | Behavior |
| --- | --- | --- |
| GET | `config` | Effective forwarding state, active ID, channel settings, `host_blocked`, `default_timeout_s` and `revision`. Secrets are represented by `has_client_key` and per-channel `has_api_key` flags only. |
| POST | `config` | Atomically update settings and return the same safe view. Maximum 64 KiB for the request and saved configuration. |
| POST | `active` | Select an existing channel with `{"active_channel":"backup"}`. Does not enable forwarding. |
| GET | `v1/models` | Fetch the active provider's `<base_url>/models`. Returns the provider's IDs, not synthetic aliases. |
| POST | `v1/chat/completions` | Send a JSON object with `model` and a non-empty `messages` array to `<base_url>/chat/completions`. Only the top-level model is mapped. `stream` is boolean and defaults to `false`. |

Both provider routes require forwarding, an active channel and its API key. Otherwise authenticated requests return `503` without a network operation. Invalid input returns `400`; oversized requests return `413`. Provider failures, blocked redirects and invalid responses produce generic `502` errors; provider timeouts return `504`. Upstream error bodies and headers are not returned.

## SDK and CLI access

Use a client that supports Chat Completions and custom headers. Set its base URL to `http://127.0.0.1:<hub-port>/api/ext/model-gateway/v1` and send the Hub owner token in `X-HyperADE-Token`. Use these headers only with the local Hub.

- With a client key set, use that key as the SDK's API key (`Authorization: Bearer <client_key>`) for **both** provider routes. A missing, malformed or mismatched key returns `401 invalid_client_key`.
- Without a client key, omit `Authorization` or use a non-empty Bearer placeholder if the SDK requires one. Never supply the provider key to the SDK. The gateway builds a new upstream request using only the active channel's API key.
- Set `"stream": true` to request `text/event-stream`. The extension **buffers and checks the entire response before returning the original SSE bytes**. This preserves event framing but does not deliver tokens as they arrive. The response must contain complete UTF-8 chat events with JSON `choices` arrays; a final `data: [DONE]` is supported. An error or reflected key even in a late event rejects the entire response.

## Channels and keys

Open **Model Gateway**, save a channel, choose **Make active**, verify the destination and then **Enable forwarding**. To try a different channel, select it, save any edits and make it active. Each request uses one snapshot of the channel and key. Changes affect subsequent requests, not calls already in flight.

Example `POST config` for initial setup, **without credentials**:

```json
{
  "enabled": false,
  "active_channel": "primary",
  "channels": [
    {
      "id": "primary",
      "base_url": "https://api.example.com/v1",
      "model_map": {"fast": "provider/model-small"},
      "timeout_s": 30
    },
    {"id": "backup", "base_url": "https://second.example.com/v1"}
  ]
}
```

- Supply the full API prefix, including `/v1` if needed. Up to 16 distinct IDs (1–32 ASCII letters, digits, underscores or hyphens, starting with a letter or digit) and 64 model aliases per channel. Unmapped models pass through unchanged.
- Omitted top-level fields stay unchanged. If supplied, `channels` replaces the list. Use `{"id":"primary"}` to keep an existing row, or include changed fields. Omit a row to remove it and its key; change or clear `active_channel` in the same request if removing the selected row.
- Enter `api_key` only in the password field or an authenticated JSON body. Omitted or blank keeps the previous key **only for the same ID and origin**. Host case and the default HTTPS port are normalized. Changing host or port clears the old key unless a different key is supplied. A path-only change keeps it. Use `null` to clear. Never put keys in URLs, model names or channel IDs.
- Set the optional gateway-wide `client_key` in **SDK & CLI access** or at the top level of `POST config`. Omitted or blank keeps it across channel switches. To remove it, select **Clear client key on save** and save, or send `{"clear_client_key":true}` without a new key. Both types of key accept up to 1024 printable ASCII characters excluding spaces, double quotes and backslashes.
- Schema 1 has scalar settings only. The Hub's optional `enabled` setting is a veto: false or malformed blocks forwarding but leaves key settings editable. True or unset still requires enabling forwarding in the tab. `active_channel` seeds the first list if it matches an ID. Missing or invalid `timeout_s` defaults to 30 seconds for new channels (range 1–60).
- The Hub stores **plaintext keys** in `<Hub data>/ext-data/model-gateway/data/channels.json`. The module uses legacy `ctx.data_dir` only when the Hub's private extension data API is unavailable. Restrict access to the entire Hub data directory and its backups, including inherited Windows permissions. The module does not store prompts, responses or request logs. Clearing a key locally does not revoke it at the provider.

## Network policy

Public HTTPS only, including for literal IPs. No local HTTP exception, credentials in the authority, queries, fragments, escaped paths or traversal. Syntax and literal addresses are checked offline. On each provider call, **all** DNS results must be public unicast. The connection uses a checked numeric IP, verifies the peer and retains the original hostname for TLS verification, SNI and HTTP Host. Environment proxies, redirects and compressed responses are disabled.

Chat JSON is limited to the Hub's 1 MiB before and after mapping. The 2 MiB response limit covers the entire JSON body or SSE stream. Non-streaming responses must be JSON objects with a `data` or `choices` array as appropriate. Connection and read operations use the configured timeout; DNS uses the system resolver. The module rejects responses reflecting a configured client or provider key or an `Authorization` field.

See [Agent setup](AGENT_SETUP.md) for installation, verification and shutdown.
