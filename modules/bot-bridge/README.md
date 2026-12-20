# Bot Bridge (`bot-bridge`)

Receive a narrow set of commands from a trusted Telegram or Feishu sender. The bridge returns **HTTP JSON**, not a chat message. It has no outbound bot client, arbitrary command runner or automatic approval mode.

## Trust boundary

Installing the module is not enough. The callback remains blocked until the owner enables the extension, sets a shared secret and explicit sender IDs, and turns on the bridge. Treat every bound sender as a decision maker. Use a private chat and a protected HTTPS relay; never publish the Hub itself.

The sole cookie-free route is the literal **POST /api/ext/bot-bridge/inbound** on normal loopback ingress, without a query. Hub ingress checks, demo isolation, tunnel authentication and all other Hub routes remain in force. The module checks provider credentials **and** sender even on owner-authenticated requests. Missing or invalid credentials, unbound senders, disabled configuration, expired timestamps and replay yield `403`. Maximum body: 32 KiB.

- **Telegram**: [webhook secret token](https://core.telegram.org/bots/api#setwebhook) in `X-Telegram-Bot-Api-Secret-Token`, not the bot API token. Read `message.from.id` as a string and commands from `message.text`. This shared token does not sign the body; protect the transport.
- **Feishu**: [request signing](https://open.feishu.cn/document/event-subscription-guide/callback-subscription/receive-and-handle-callbacks) uses hex SHA-256 over UTF-8 `timestamp + nonce + encrypt_key` followed by the exact body bytes. Send `X-Lark-Request-Timestamp` (Unix seconds, ±300 s), `X-Lark-Request-Nonce` and `X-Lark-Signature`. Live nonce hashes are retained across reloads, up to 1,024; a full cache rejects requests rather than evicting live entries. The supported event has `event.sender.sender_id.open_id` and `event.message.content` containing JSON with `text`. Encrypted envelopes and subscription challenges are not accepted. A trusted relay must verify and decrypt encrypted events, then sign the exact forwarded plain JSON with a separate bridge key.

## Commands

| Command | Response |
| --- | --- |
| `/status` | Task, running task, node and online node counts only. |
| `/inbox` | Pending count and up to 20 IDs with source and kind. Filtered items show only a placeholder. Review details in the Hub before acting. |
| `/approve <id>` | One-time accept only. No options, answers or persistent grants. Filtered accepts are blocked. |
| `/decline <id> [reason]` | Decline with an optional single-line reason (up to 1,000 characters). Reasons go to the Hub inbox, not the bridge audit. |

Use the **inbox ID**, not an upstream request ID. Both actions use the Hub's shared decision settlement. An in-progress claim returns `409` (`approval_in_progress`), while a settled item returns `200` with `already_settled: true`; check the Hub for the final outcome. Other commands (including `/ask`) return `400`, never a write.

## Owner routes

Under `/api/ext/bot-bridge/` with normal Hub authentication:

- `GET config` → `enabled` (default false), `provider` (default telegram), `has_secret`, `allowed_sender_ids` (default empty).
- `POST config` → same masked response. Update any of these settings using `secret` instead of `has_secret`. Blank keeps the secret; null clears it. Up to 64 distinct string IDs (1–128 letters, digits, underscores or hyphens). Maximum 16 KiB. The private file holds the secret, not a hash; protect the Hub data directory.
- `GET audit` → last 50 inbound results in memory, newest first. Only time, provider, command category and HTTP status are kept. No message, reason, sender or header values.

See [Agent setup](AGENT_SETUP.md) for enablement and revocation.
