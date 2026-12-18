# HyperADE packages

For the one-line commands see the [quickstart](../README.md#30-second-quickstart).
Each [release](https://github.com/M47E1/HyperADE/releases/latest) has eight packages and
`SHA256SUMS.txt`. For tag `vX.Y.Z`:

| Package | Standard | Commercial |
| --- | --- | --- |
| Windows x64 ZIP | `HyperADE-vX.Y.Z-win-x64-{lite,full}.zip` | `HyperADE-vX.Y.Z-win-x64-commercial-{lite,full}.zip` |
| Windows x64 Setup | `HyperADE-X.Y.Z-win-x64-{Lite,Full}-Setup.exe` | None |
| macOS / Linux | `HyperADE-vX.Y.Z-portable.tar.gz` | `HyperADE-vX.Y.Z-commercial-portable.tar.gz` |

HyperADE source is MIT-licensed. Standard includes 28 non-commercial sprites.
`-commercial` builds disable sprite loading and exclude those sprites. Keep the
[third-party notices](../THIRD_PARTY_NOTICES.md) and bundled runtime licenses intact.
The **Lite ZIP target is < 2.5 MiB**; it does not include Python or .NET.

## Check the download before extracting or running it

Download the package and checksum list from the **same tag**. Compare the entire
digest to the **single** entry for the exact filename; stop on a missing or duplicate
entry or a mismatch. Use `Get-FileHash -Algorithm SHA256 -LiteralPath <file>` on Windows,
`shasum -a 256 <file>` on macOS or `sha256sum -- <file>` on Linux. A checksum is not a signature.

## Install or upgrade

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

Render the [formula template](../packaging/homebrew/hyperade.rb.tmpl) as
`Formula/hyperade.rb` in the tap. Replace `{{VERSION}}` with `X.Y.Z` (no leading
`v`) and `{{SHA256}}` with the exact digest for
`HyperADE-vX.Y.Z-commercial-portable.tar.gz` from that release, not the Standard
archive. Run `brew test hyperade` before publishing the tap. A template is not a
published formula.
