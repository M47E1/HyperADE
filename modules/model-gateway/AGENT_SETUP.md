# Model Gateway — Agent Setup

ID: `model-gateway` | Target: `hub` | Slot: `nav_tab` | No elevated Hub grants

## Install and verify offline

1. Review [network and key handling](README.md) with the owner. Use a Hub that passes the trusted `direct_loopback_owner` flag to extensions. No extra port, relay, service or adapter is required.
2. From source run `python -B -S -X utf8 scripts/hyperade.py ext check modules/model-gateway`. Expect network import warnings, not errors. Inspect the actual source and tree hash before approving any warning.
3. For a release containing this module, install with `python -B -S -X utf8 scripts/hyperade.py ext install model-gateway`. With owner approval of the hash and warnings, enable it in Extensions or use `python -B -S -X utf8 scripts/hyperade.py ext enable model-gateway --accept-warnings`. For local development only, load reviewed source explicitly with `python -B -S -X utf8 scripts/hyperade.py up --ext-dir modules/model-gateway`.
4. Open **Model Gateway** on the primary local Hub. Verify **Off**. Without enabling forwarding, an authenticated `GET /api/ext/model-gateway/v1/models` should return `503`. A forwarded request must not reach the provider. Never try to supply the owner flag as an HTTP header.

## Configure and rotate

- Check the Hub data directory is private. Have the owner enter the public HTTPS API prefix and key in the tab, not in chat, a shell command, an alias or a URL. The tab never populates the password field from stored data.
- Save the channel, check the destination, choose **Make active**, and enable forwarding **only with explicit owner approval**. If blocked by the host, review the scalar forwarding setting in Extensions. The tab is the place to manage channel keys.
- For SDKs and CLIs, use the local Hub token plus the optional client Bearer key on the two `v1/` routes only. Never add `Authorization` to `config` or `active`. See [SDK and CLI access](README.md#sdk-and-cli-access) for setup and buffered SSE behavior.
- Only after approval, check the provider's models and use a non-sensitive test message. Provider requests can incur charges. Do not copy provider keys into client configuration or retry against a different provider automatically.
- Disable forwarding before rotating or changing destinations. Save a new key or select **Clear stored key on save**. A change of origin never inherits the previous key. Revoke old credentials at the provider separately.
- For shutdown, disable forwarding, clear saved keys if requested, then disable the extension. Disabling alone preserves its settings.
