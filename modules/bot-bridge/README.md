# Bot Bridge (`bot-bridge`)

Receive a narrow set of commands from a trusted Telegram or Feishu sender. The bridge returns **HTTP JSON**. **Private replies** are optional and off by default. There is no arbitrary command runner or automatic approval mode.

## Trust boundary

Enable the extension, set a shared webhook secret and turn on ingress. Commands additionally require explicit sender IDs. Treat every bound sender as a decision maker. Use a private chat and a protected HTTPS relay; never publish the Hub itself.

The sole cookie-free route is the literal **POST /api/ext/bot-bridge/inbound** on normal loopback ingress, without a query. Hub ingress checks, demo isolation, tunnel authentication and all other Hub routes remain in force. The module checks provider credentials **and** sender even on owner-authenticated requests. Missing or invalid credentials, unbound senders, disabled configuration, expired timestamps and replay yield `403`. Maximum body: 32 KiB.

- **Telegram**: [webhook secret token](https://core.telegram.org/bots/api#setwebhook) in `X-Telegram-Bot-Api-Secret-Token`, not the bot API token. Read `message.from.id` as a string and commands from `message.text`. This shared token does not sign the body; protect the transport.
- **Feishu**: [request signing](https://open.feishu.cn/document/event-subscription-guide/callback-subscription/receive-and-handle-callbacks) uses hex SHA-256 over UTF-8 `timestamp + nonce + encrypt_key` followed by the exact body bytes. Send `X-Lark-Request-Timestamp` (Unix seconds, ±300 s), `X-Lark-Request-Nonce` and `X-Lark-Signature`. Live nonce hashes are retained across reloads, up to 1,024; a full cache rejects requests rather than evicting live entries. The supported event has `event.sender.sender_id.open_id` and `event.message.content` containing JSON with `text`. For encrypted callbacks a trusted relay must first verify and decrypt the envelope, then sign the exact forwarded plain JSON with a separate bridge key. The bridge rejects envelopes containing `encrypt`.

Feishu subscription verification uses **the same signature, time window, body limit and persistent nonce cache**. A signed `type: "url_verification"` needs no sender. Its `challenge` must be 1–256 printable characters, not blank and not contain a stored credential. Success returns only `200 {"challenge": ...}`, unchanged. Verification never runs a command or sends a message. A verification token alone is not a signature.

## Commands

| Command | Response |
| --- | --- |
| `/status` | Task, running task, node and online node counts only. Requests the latest 200 tasks from Hubs supporting a limited projection. |
| `/inbox` | Pending count and up to 20 IDs with source and kind. Filtered items show only a placeholder. Review details in the Hub before acting. |
| `/approve <id>` | One-time accept only. No options, answers or persistent grants. Filtered accepts are blocked. |
| `/decline <id> [reason]` | Decline with an optional single-line reason (up to 1,000 characters). Reasons go to the Hub inbox, not the bridge audit. |

Use the **inbox ID**, not an upstream request ID. Both actions use the Hub's shared decision settlement. An in-progress claim returns `409` (`approval_in_progress`), while a settled item returns `200` with `already_settled: true`; check the Hub for the final outcome. Other commands (including `/ask`) return `400`, never a write.

On older Hubs exposing only the zero-argument status aggregate, requests share a snapshot for two seconds. This reduces repeated work but cannot limit the rows read by that Hub. The bridge never reads the task store itself.

## Optional private replies

In **Bot Bridge → Private replies**, set the selected provider's token, turn on replies and save. This is independent of enabling inbound commands. With replies off the bridge does not resolve DNS or contact either provider.

- **Telegram**: use a bot API token, distinct from the webhook secret. [sendMessage](https://core.telegram.org/bots/api#sendmessage) goes to the allowed positive numeric user ID, never the incoming chat ID.
- **Feishu / Lark**: provide a valid [tenant access token](https://open.feishu.cn/document/server-docs/authentication-management/access-token/tenant_access_token_internal) with permission to [send messages](https://open.feishu.cn/document/server-docs/im-v1/message/create) to the allowed open ID. Choose the matching region. Renew expired tokens manually. The bridge does not store an app secret or make a second request to exchange credentials.

Each successful command can send **one** text message: counts for status or inbox, or a decision receipt. No IDs, message text, reasons, headers or raw results are included in the text. The original HTTP response does not change if sending fails. No retries, redirects, environment proxies or user-supplied URLs. Only HTTPS on port 443 to `api.telegram.org`, `open.feishu.cn` or `open.larksuite.com` is supported. All returned IPv4 addresses must be public; one is pinned while TLS verifies the official hostname. The callback waits at most 2.5 seconds for a reply attempt, with at most four concurrent workers and a 16 KiB provider response limit.

## Owner routes

Under `/api/ext/bot-bridge/` with normal Hub authentication:

- `GET config` → `enabled` (default false), `provider` (default telegram), `has_secret`, `allowed_sender_ids` (default empty).
- Once reply settings are configured, responses also include `outbound_enabled` (default false), `feishu_host` (default `open.feishu.cn`), `has_telegram_bot_token` and `has_feishu_tenant_access_token`. Absence of these fields means replies are off.
- `POST config` → same masked response. Write `secret`, `telegram_bot_token` and `feishu_tenant_access_token` instead of the masks. Blank or omitted keeps a credential; null clears it. Replace or clear the bearer token when changing region. Switching providers turns replies off unless explicitly re-enabled. Up to 64 distinct string IDs (1–128 letters, digits, underscores or hyphens). Maximum 16 KiB. Protect the Hub data directory: the private file stores credentials, not hashes.
- `GET audit` → last 50 inbound results in memory, newest first. Time, provider, command category and HTTP status only, plus an optional `outbound` code (`sent`, `not_configured`, `busy`, `timeout` or `failed`). No message, reason, sender or header values.

See [Agent setup](AGENT_SETUP.md) for enablement and revocation.
