# Bot Bridge — Agent Setup

ID: `bot-bridge` | Target: `hub` | Slot: `nav_tab`

## Quick Setup

1. Check source with `python -B -S -X utf8 scripts/hyperade.py ext check modules/bot-bridge`.
2. For a catalog containing this release, use `python -B -S -X utf8 scripts/hyperade.py ext install bot-bridge`. Ask the owner to verify the hash and permissions before `python -B -S -X utf8 scripts/hyperade.py ext enable bot-bridge`. For local development only, explicitly load reviewed source with `python -B -S -X utf8 scripts/hyperade.py up --ext-dir modules/bot-bridge`.
3. On a compatible live Hub, open **Bot Bridge**. Leave inbound disabled while setting one provider, a unique random webhook secret and the intended user's Telegram numeric ID or Feishu open ID. Use the private form, not command history. Save and confirm the secret is masked.
4. Configure a trusted relay for **only** the exact inbound POST. Preserve the signed headers and exact bytes; do not forward Hub credentials. For encrypted Feishu delivery, follow the [relay requirements](README.md#trust-boundary). Never substitute a verification token for a signature.
5. With owner authorization enable inbound. Verify a missing signature and an unbound sender both return `403`, then try `/status` and `/inbox`. Check **Recent inbound activity**. Test decisions only on disposable, explicitly authorized prompts.

## Disable or rotate

Disable inbound and save first. Remove sender IDs and clear the secret via the authenticated module route (`POST config` with `{"enabled":false,"allowed_sender_ids":[],"secret":null}`) or replace it before switching providers. Revoke the upstream webhook separately. Disabling an extension does not erase its private settings.
