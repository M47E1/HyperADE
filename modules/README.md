# HyperADE Official Modules

Official demo modules live under `modules/`. Every module is **zero-dependency** (Python 3.10+ stdlib, runnable with `python -S`) and **zero-build** (plain ES modules and CSS).

Modules in this directory are **not** bundled into the core portable archive or desktop installer (`scripts/package_portable.py` and `scripts/package-win.ps1` only package `packages/`, built Web UI assets, and license notices). Instead, modules are downloaded on demand from the release catalog with **SHA-256 verification** and remain **disabled by default** until the owner explicitly confirms the extracted directory's SHA-256 tree hash and enables them.

See [docs/extension-agent-guide.md](../docs/extension-agent-guide.md) for the complete Extension API v1.2 contract and [registry.json](registry.json) for the current `schema: 1` catalog index (currently empty until the demo modules below land).

## Planned Official Modules

| ID | Status | Summary |
| --- | --- | --- |
| `local-rag` | Planned | Local workspace/document search and `@` context provider. |
| `info-feed` | Planned | Configurable feed and briefing tab with badge polling. |
| `openai-compute` | Planned | OpenAI-compatible remote compute/endpoint card with masked API key config. |
| `webhook-inbox` | Planned | Inbound webhook receiver tab with unread badge counter. |
| `api-connector` | Planned | Configurable HTTP API connector with masked secret storage. |

## Packaging & Validation

Use `scripts/build_modules.py` to validate every module subdirectory and build deterministic `.tar.gz` archives (`hyperade-mod-<id>-<version>.tar.gz`) plus `registry.json`:

```sh
# Validate manifests, tree hygiene, and byte-for-byte determinism without writing files
python -B -S -X utf8 scripts/build_modules.py --check

# Build archives and registry.json for a release tag (defaults to latest release URL)
python -B -S -X utf8 scripts/build_modules.py --tag v0.6.0 --out-dir dist/modules --registry-out dist/modules/registry.json
```

Pass `--base-url <https-url>` instead of `--tag` to target a custom HTTPS mirror (no credentials, query string, or fragment). Text files (`.py`, `.json`, `.js`, `.mjs`, `.css`, `.md`, `.txt`, `.svg`) are normalized from `\r\n` to `\n`, and archive headers use fixed metadata (`mtime=0`, `uid=0`, `gid=0`, empty owner/group, `0644` files, `0755` dirs) with gzip `mtime=0`.

## Scaffolding & Local Testing

```sh
# Scaffold a new extension and run static + manifest checks (v0.6.0 ext CLI)
hyperade ext init my-module
hyperade ext check ./my-module

# Load an unpacked local module directly from source
python -B -S -X utf8 scripts/hyperade.py up --ext-dir ./my-module
```
