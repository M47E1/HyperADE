# HyperADE Official Modules

The 11 official modules live under `modules/`. Every module is **zero-dependency** (Python 3.10+ stdlib, runnable with `python -S`) and **zero-build** (plain ES modules and CSS).

Modules in this directory are **not** bundled into the core portable archive or desktop installer (`scripts/package_portable.py` and `scripts/package-win.ps1` only package `packages/`, built Web UI assets, and license notices). Instead, modules are downloaded on demand from the release catalog with **SHA-256 verification** and remain **disabled by default** until the owner explicitly confirms the extracted directory's SHA-256 tree hash and enables them.

See [docs/extension-agent-guide.md](../docs/extension-agent-guide.md) for the complete Extension API v1.2 contract and [registry.json](registry.json) for the current `schema: 1` catalog index.

## Official Demo Modules

| ID | Version | Slots | Trigger | Summary |
| --- | --- | --- | --- | --- |
| [`local-rag`](local-rag/README.md) | `0.1.0` | `nav_tab` | `@rag` | Local/self-hosted retrieval search tab and `@rag` context provider (28 KiB pre/post-redaction UTF-8 cap). |
| [`info-feed`](info-feed/README.md) | `0.1.0` | `nav_tab` (`badge`) | - | Manual-refresh RSS, Atom and JSON Feed reader with multiline URL editing, limited redirects and an unread count. |
| [`openai-compute`](openai-compute/README.md) | `0.1.0` | `fleet_compute_card` | - | On-demand probe for OpenAI-compatible `/models` endpoints (Ollama, LM Studio, vLLM, or hosted). |
| [`webhook-inbox`](webhook-inbox/README.md) | `0.1.0` | `nav_tab` (`badge`), `topology_header_widget` | - | Fail-closed inbound webhook inbox with HMAC-SHA256 verification and 100-event ring buffer. |
| [`api-connector`](api-connector/README.md) | `0.1.0` | `nav_tab` | - | Blank REST API connector template with masked secret storage and safe GET/POST tester. |
| [`quota-panel`](quota-panel/README.md) | `0.1.0` | `nav_tab` | - | Observed HyperADE turns, durations and success rates by engine and node, plus manual reset reminders. |
| [`bot-bridge`](bot-bridge/README.md) | `0.2.0` | `nav_tab` | - | Two-way Telegram and Feishu bridge: authenticated commands, sender allowlist, Feishu `url_verification`, windowed `/status`, inbox and one-time decisions. Outbound replies are opt-in. |
| [`design-picker`](design-picker/README.md) | `0.1.0` | `nav_tab` | - | Local bookmarklet and reviewed DOM/CSS captures for Commander, up to 50 in memory. |
| [`issue-tracker`](issue-tracker/README.md) | `0.1.0` | `nav_tab` | - | On-demand GitHub CLI, Linear, Jira and GitLab issue templates with copyable worktree plans. |
| [`cloud-vm-recipes`](cloud-vm-recipes/README.md) | `0.1.0` | `nav_tab` | - | Offline RunPod, Vast.ai and Lambda worker launch cards with invitation placeholders. |
| [`model-gateway`](model-gateway/README.md) | `0.1.0` | `nav_tab` | - | Direct loopback owner only. Opt-in OpenAI-compatible models and chat with SSE streaming, a Bearer forwarding key for `/v1`, per-channel provider keys and model aliases. |

Each module ships `extension.json`, `backend.py`, `ui/index.js`, `ui/style.css`, `README.md`, and `AGENT_SETUP.md`. None of the modules make outbound network requests on import or startup.

For each of `quota-panel` and `bot-bridge`, the Hub pins two directory SHA-256 hashes for official privileges. These are distinct from the compressed archive checksum in `registry.json`. Verify both the source tree and the extracted release tree, which also contains `<id>/LICENSE`. A managed install still requires confirmation of its actual directory hash. If any file changes and the tree matches neither pin, ordinary trust or warning acceptance cannot grant official privileges.

Quota Panel and Bot Bridge require a Hub with the matching capability grants. Schema 1 uses a bracketed declaration at the start of `permissions_note`; the Hub also checks the module ID, target and active registration. Their tabs manage list-valued settings under their own private `ext-data/<id>` directories, not the generic scalar settings form. Only Bot Bridge has a provider-authenticated inbound route. Webhook Inbox still requires Hub authentication.

Model Gateway needs no capability grant. It requires a Hub that supplies the trusted `direct_loopback_owner` request flag; older hosts fail closed. Configure channels and keys in its tab, not in the scalar settings form.

## Packaging & Validation

Use `scripts/build_modules.py` to validate every module subdirectory and build deterministic `.tar.gz` archives (`hyperade-mod-<id>-<version>.tar.gz`) plus `registry.json`:

```sh
# Validate manifests, tree hygiene, and byte-for-byte determinism without writing files
python -B -S -X utf8 scripts/build_modules.py --check

# Example: prepare a tag-pinned catalog, not the default latest-release URL
python -B -S -X utf8 scripts/build_modules.py --tag v1.0.1 --out-dir dist/modules --registry-out dist/modules/registry.json
```

Pass `--base-url <https-url>` instead of `--tag` to target a custom HTTPS mirror (no credentials, query string, or fragment). Text files (`.py`, `.json`, `.js`, `.mjs`, `.css`, `.md`, `.txt`, `.svg`) are normalized from `\r\n` to `\n`, and archive headers use fixed metadata (`mtime=0`, `uid=0`, `gid=0`, empty owner/group, `0644` files, `0755` dirs) with gzip `mtime=0`.

## Installing, Scaffolding & Local Testing

Seven modules use standard-library networking for requests you configure: `api-connector`, `bot-bridge`, `info-feed`, `issue-tracker`, `local-rag`, `model-gateway` and `openai-compute`. For these, `ext check` should report only `network_import` warnings and no errors. Review the destination and code before accepting warnings. Acceptance is tied to the exact directory hash; it does not waive errors or replace owner trust. `quota-panel` requires no network imports.

```sh
# Check the source tree; the installed tree has its own hash
python -B -S -X utf8 scripts/hyperade.py ext check modules/local-rag

# Managed install: verify the archive, then review the installed tree before enabling
python -B -S -X utf8 scripts/hyperade.py ext install local-rag
```

After verifying the installed directory hash and reviewing the scan with the owner:

```sh
python -B -S -X utf8 scripts/hyperade.py ext enable local-rag --accept-warnings
```

For development, scaffold a new extension (`--template`: `rag`, `feed`, `compute`, `api`):

```sh
python -B -S -X utf8 scripts/hyperade.py ext init my-module --template api
```

Or load a reviewed source tree directly instead of a managed install:

```sh
python -B -S -X utf8 scripts/hyperade.py up --ext-dir modules/local-rag
```
