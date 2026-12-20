# HyperADE packages

For the one-line commands see the [quickstart](../README.md#30-second-quickstart).
Each release build prepares eight application packages. Check the actual tag on
[Releases](https://github.com/M47E1/HyperADE/releases/latest) before downloading. For tag `vX.Y.Z`:

| Package | Standard | Commercial |
| --- | --- | --- |
| Windows x64 ZIP | `HyperADE-vX.Y.Z-win-x64-{lite,full}.zip` | `HyperADE-vX.Y.Z-win-x64-commercial-{lite,full}.zip` |
| Windows x64 Setup | `HyperADE-X.Y.Z-win-x64-{Lite,Full}-Setup.exe` | None |
| macOS / Linux | `HyperADE-vX.Y.Z-portable.tar.gz` | `HyperADE-vX.Y.Z-commercial-portable.tar.gz` |

HyperADE source is MIT-licensed. Standard includes 28 non-commercial sprites.
`-commercial` builds disable sprite loading and exclude those sprites. Keep the
[third-party notices](../THIRD_PARTY_NOTICES.md) and bundled runtime licenses intact.
In v1.0.1+, each Windows Lite ZIP (Standard or Commercial) must be **< 3.00 MiB**
(3,145,728 bytes). The v1.0.0 limit was **< 2.5 MiB** (2,621,440 bytes).
The extracted Lite folder has a separate **< 6 MiB** check (6,291,456 bytes).
Lite does not include Python or .NET.
macOS and Linux ship the CLI + PWA, not native desktop shells. Native shells
are deferred to v1.1; community contributions are welcome. The maintained UI
languages are Simplified Chinese (`zh-CN`) and English (`en`) only.

The draft also includes 11 [module archives](../modules/README.md), each with
`<id>/LICENSE`, a tag-pinned `registry.json` and `hyperade.rb`. The single
`SHA256SUMS.txt` lists all 21 payloads, not itself.

## Check the download before extracting or running it

Download the package and checksum list from the **same tag**. Compare the entire
digest to the **single** entry for the exact filename; stop on a missing or duplicate
entry or a mismatch. Use `Get-FileHash -Algorithm SHA256 -LiteralPath <file>` on Windows,
`shasum -a 256 <file>` on macOS or `sha256sum -- <file>` on Linux. A checksum is not a signature.

## Install or upgrade

1. Stop the Hub and Nodes, then back up **each entire data directory**, including
   keys, extension data, the database and any sidecar files. Keep backups private.
   The default Hub directory is `%LOCALAPPDATA%\HyperADE\hub-data` on Windows or
   `$XDG_STATE_HOME/hyperade/hub-data` (normally `~/.local/state/hyperade/hub-data`)
   elsewhere. Include any custom `--data-dir` and separate receive directories.
2. Rename [conflicting custom ACP IDs](#cli-name-conflicts) before upgrading.
   In mixed deployments, **upgrade Nodes first, then the Hub**. Older Nodes may
   block [v2 negotiation](architecture.md#aead-v2-message-body-encryption).
3. **Never downgrade in place on a shared or migrated data directory.** For
   rollback, restore the pre-upgrade backup to a separate directory and run the
   matching old version there. A saved application folder is not a data backup.

### Platform options

- **macOS:** prefer Homebrew (`brew install <tap>/hyperade` once the
  [tap formula](#homebrew) is published) or use `sh scripts/install.sh` now.
  We do not distribute an unsigned `.dmg`.
- **Linux:** use `sh scripts/install.sh`, then `hyperade desktop install [--service]`.
- On either platform the script accepts `[--commercial | --standard] [--version vX.Y.Z]`.
  Python 3.10+ runs the prebuilt UI without Node.js or pip. The script switches
  `~/.local/share/hyperade/current` atomically and never edits shell profiles.
  Use `~/.local/bin/hyperade` if that directory is not already on your PATH.
  For an offline install, place the **originally named** release tarball and its
  `SHA256SUMS.txt` together and run
  `sh scripts/install.sh --from-dir ./download --version vX.Y.Z --commercial`
  (omit `--commercial` for a fresh Standard install). The same digest check applies.
- Windows: close HyperADE, then run `.\scripts\install.ps1 [-Edition full|lite] [-Commercial] [-Version vX.Y.Z] [-SkipShortcut]`.
  The ZIP installer replaces only `%LOCALAPPDATA%\HyperADE\app` (or `-InstallDir`),
  retaining the old folder as `.previous-*`. User data stays in the sibling `hub-data`.
  Lite needs Python 3.10+ and .NET 8 Desktop x64; Full includes both. Both need WebView2 Evergreen.
- First install defaults to Standard (Lite on Windows). Omitted options keep the installed
  edition. Only an explicit `--standard` or `-Commercial:$false` opts back into sprites.
  Windows in-app updates never change edition or runtime. If `manifest.json` is missing
  or disagrees with the files, install a verified package in a fresh folder rather than guessing.

### Optional crypto

For Web Push or LAN AEAD v2 in v1.0.1+, install `cryptography>=42,<45` in a
private virtual environment for the Hub:

- **`install.sh`, Homebrew or portable installs:** Run `hyperade crypto enable`,
  then verify with `hyperade crypto status`.
- **Windows ZIP or Setup:** These packages do not include a `hyperade` CLI
  wrapper, and `HyperADEShell.exe` does not accept `crypto` subcommands.
  From a source checkout matching the installed version, use Python 3.10+
  with `venv` support to run `python scripts/hyperade.py crypto enable` and
  then `python scripts/hyperade.py crypto status` before starting `HyperADEShell.exe`.

`HyperADEShell.exe`, the `install.sh` and Homebrew launchers, `hyperade up`
and `hyperade hub` automatically start the **Hub** in the verified environment
with `-I -B`. Without crypto enabled, Lite defaults to `-I -S -B`.

LAN Mesh requires `cryptography` on both ends. A **standalone Node**
(`hyperade node`) does not load the Hub's private environment. Install
`hyperade[crypto]` in the Node's own Python environment and start the Node
as described in [the Node Agent guide](../packages/node-agent/README.md).

In v1.0.0, `HyperADEShell.exe`, the `install.sh` and Homebrew wrappers, and the
launchers and services created by `hyperade desktop` start Python with `-I -S -B`.
They do not load packages from the environment's site-packages directory.
For Web Push or LAN AEAD v2, install the optional `hyperade[crypto]` extra with
`pip install '.[crypto]'` from the source checkout. Start the Hub with that
environment's standard Python interpreter, e.g. `python3 scripts/hyperade.py up --open`
with the UI built. LAN Mesh sessions need the extra on both ends.

## CLI name conflicts

The built-in IDs `goose`, `auggie`, `cline` and `copilot` are reserved. Give any
custom ACP entries using those IDs distinct names, including entries in
`HYPERADE_ACP_CUSTOM`. This does not mean renaming the executable.

On each Node, check `Get-Command -All <name>` (PowerShell) or `command -v <name>`
before enabling an experimental preset. Verify the path and publisher: a
same-named binary need not be the intended agent. The presets expect Goose
(`goose acp`), Augment Code (`auggie --acp`), Cline (`cline --acp`) and GitHub
Copilot (`copilot --acp --stdio`). If names collide, configure the trusted
absolute executable path and rescan before starting a turn. Windows discovery
skips the VS Code Copilot shim; the preset needs a standalone Copilot CLI.

## Desktop entry and optional user service

`hyperade up --app` first tries the configured loopback Hub. It verifies a fresh
nonce/proof and requests a one-use browser ticket **on that same connection**.
Reusing a Hub does not start or stop a second service. With no listener, the
launcher runs a foreground Hub; a failed proof stops the launch. Isolated and
ephemeral-port launches do not reuse a service. Non-loopback URLs carry no ticket.
The launcher tries Chrome, Edge, then Brave in app-window mode, falling back to the
default browser as with `--open`. Use `--open` instead for phone QR workflows.

| Command | Linux | macOS |
| --- | --- | --- |
| `hyperade desktop install` | Application menu entry in `$XDG_DATA_HOME/applications` (default `~/.local/share/applications`) | Double-click `~/Applications/HyperADE.command` |
| `hyperade desktop install --service` | Also write `$XDG_CONFIG_HOME/systemd/user/hyperade-hub.service` (default `~/.config/systemd/user`) | Also write `~/Library/LaunchAgents/io.hyperade.hub.plist` |
| `hyperade desktop install --enable-service` | Include the unit and run `systemctl --user enable --now hyperade-hub.service` | Set `RunAtLoad` and bootstrap the agent in the current GUI session |

Only `--enable-service` calls a service manager. Both services run the foreground
Hub as the current user, without a browser. Closing an app window does not shut
down the Hub. To remove an enabled service, first run
`systemctl --user disable --now hyperade-hub.service` on Linux or
`launchctl bootout "gui/$(id -u)/io.hyperade.hub"` on macOS. Then run
`hyperade desktop remove --service`. Without `--service`, removal only targets
the shortcut. Run removal from the same installation: edited, unrelated or linked
entries are refused. Hub data is not removed.

## Build

The Windows build host needs Python 3.10+ (`python`), .NET 8 SDK and Node.js.
Run `npm ci` in `packages/web-ui` on the **build host only**. From the repository root:

```powershell
./scripts/package-win.ps1                            # Standard Lite
./scripts/package-win.ps1 -Standalone                # Standard Full
./scripts/package-win.ps1 -Commercial                # Commercial Lite
./scripts/package-win.ps1 -Commercial -Standalone    # Commercial Full
```

Use new output folders. The [release workflow](../.github/workflows/release.yml)
uses the matching prebuilt UI for each tarball. For example:

```sh
python3 scripts/package_portable.py dist/portable --archive tar.gz --web-dist dist/HyperADE-win-x64/web-dist
python3 scripts/package_portable.py dist/commercial-portable --commercial --archive tar.gz --web-dist dist/HyperADE-win-x64-commercial-lite/web-dist
```

Both packagers build `hyperade-node.pyz` and its `.sha256` sidecar inside
`hub/hyperade_hub_gateway/` (Windows) or `packages/hub-gateway/hyperade_hub_gateway/`
(portable). A source checkout uses its own builder first. A packaged Hub rejects
missing, linked, oversized or mismatched files. The sidecar checks integrity, not origin.

For an annotated `vX.Y.Z` tag, the workflow checks the tag against the checkout,
builds the tag-specific module catalog, verifies the packages and checks the tag
again before creating a **draft**. Review the artifacts and checksums before
publishing manually. A manual rebuild must select the same tag, not a branch.

## Submission templates

Drafts only. Replace `X.Y.Z` and each digest with the matching release values.
Use sprite-free archives for redistribution. Do not label the Standard Setup as Commercial.

**winget** — installer entry for a Commercial Full ZIP:

```yaml
PackageIdentifier: M47E1.HyperADE.Commercial
PackageVersion: X.Y.Z
InstallerType: zip
NestedInstallerType: portable
NestedInstallerFiles:
  - RelativeFilePath: HyperADE-win-x64-commercial-full\HyperADEShell.exe
Installers:
  - Architecture: x64
    InstallerUrl: https://github.com/M47E1/HyperADE/releases/download/vX.Y.Z/HyperADE-vX.Y.Z-win-x64-commercial-full.zip
    InstallerSha256: <ZIP_SHA256>
```

**Scoop** — bucket manifest:

```json
{
  "version": "X.Y.Z",
  "homepage": "https://github.com/M47E1/HyperADE",
  "license": "MIT",
  "architecture": {
    "64bit": {
      "url": "https://github.com/M47E1/HyperADE/releases/download/vX.Y.Z/HyperADE-vX.Y.Z-win-x64-commercial-full.zip",
      "hash": "<ZIP_SHA256>",
      "extract_dir": "HyperADE-win-x64-commercial-full"
    }
  },
  "shortcuts": [["HyperADEShell.exe", "HyperADE"]]
}
```

### Homebrew

The workflow renders the [formula template](../packaging/homebrew/hyperade.rb.tmpl)
as `hyperade.rb` using `X.Y.Z` (no leading `v`) and the SHA-256 of
`HyperADE-vX.Y.Z-commercial-portable.tar.gz`, not the Standard archive.
Publishing a tap is separate: review the generated formula, place it at
`Formula/hyperade.rb` and run `brew test hyperade` before publication.
