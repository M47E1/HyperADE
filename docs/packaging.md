# HyperADE release packages

Use **standard** packages for non-commercial use with the optional character sprites. Use **commercial** packages when you need a build without that artwork: the UI uses its built-in fallback visuals and the packages contain no `theme/sprites/*.webp` files. Keep the shipped `LICENSE` and `THIRD_PARTY_NOTICES.md`; see the [third-party notices](../THIRD_PARTY_NOTICES.md) for the separate artwork terms.

## Pick a release asset

`<tag>` includes the leading `v`; `<version>` omits it.

| Platform and format | Files on the [GitHub release](https://github.com/M47E1/HyperADE/releases) | Requirements |
| --- | --- | --- |
| Windows x64 standard Setup | `HyperADE-<version>-win-x64-Full-Setup.exe`, `HyperADE-<version>-win-x64-Lite-Setup.exe` | Per-user Inno installers. Both use WebView2 Evergreen; Lite also needs Python 3.10+ and the .NET 8 Desktop Runtime x64. Full includes Python and .NET. |
| Windows x64 standard ZIP | `HyperADE-<tag>-win-x64-full.zip`, `HyperADE-<tag>-win-x64-lite.zip` | Same runtimes as Setup; extract and run `HyperADEShell.exe` or use the PowerShell installer below. |
| Windows x64 commercial ZIP | `HyperADE-<tag>-win-x64-commercial-full.zip`, `HyperADE-<tag>-win-x64-commercial-lite.zip` | Same Full/Lite runtime split. There is no commercial Setup EXE. |
| macOS and Linux portable tarball | `HyperADE-<tag>-portable.tar.gz`, `HyperADE-<tag>-commercial-portable.tar.gz` | Python 3.10+ and a POSIX shell; the UI is prebuilt in `web-dist/`. No Node.js, `pip` install, or admin rights needed. |

## One-line install

The commands below run the installer from the repository's `main` branch. Inspect the script first if you prefer to run a reviewed copy. Both installers default to the latest GitHub release; the version flag pins the **release payload**, not the bootstrap script. Stop the app normally before replacing an existing installation.

One-line installers require a release tag that publishes the new-format release assets with `manifest.json` inside the archives.

**macOS / Linux** (latest, standard on a fresh install):

```sh
installer=$(curl -fsSL https://raw.githubusercontent.com/M47E1/HyperADE/main/scripts/install.sh) && sh -c "$installer" --
```

Append `--commercial` for the sprite-free package, `--standard` to explicitly select the standard edition, or `--version <tag>` to pin a published tag. Files are installed to `~/.local/share/hyperade/current`. The installer will not overwrite someone else's `~/.local/bin/hyperade` launcher. Run `~/.local/bin/hyperade up`, or `hyperade up` if `~/.local/bin` is already on `PATH`. The installer does not edit shell startup files or change `PATH`.

**Windows PowerShell** (latest standard Lite on a fresh install):

```powershell
& ([scriptblock]::Create((Invoke-WebRequest -UseBasicParsing 'https://raw.githubusercontent.com/M47E1/HyperADE/main/scripts/install.ps1').Content))
```

Append `-Edition full`, `-Commercial`, `-Commercial:$false`, `-Version <tag>`, `-InstallDir 'D:\Apps\HyperADE'`, or `-SkipShortcut` as needed. Omit `-Edition` on a rerun to keep the installed Full or Lite edition. The default is `%LOCALAPPDATA%\Programs\HyperADE-portable`, separate from the Setup EXE folder (`Programs\HyperADE`) and user data root (`%LOCALAPPDATA%\HyperADE`). The script rejects any target that overlaps the data root, never changes `PATH`, and leaves an existing desktop shortcut alone if it points to another app location. With `-SkipShortcut`, run `HyperADEShell.exe` directly from the installation directory.

**Re-running either installer preserves a commercial installation.** An explicit request for the standard edition cannot replace a commercial install. Before download, both installers also reject an existing directory with no `manifest.json`, unknown or changed files, or unexpected directories (including a custom data directory such as `my-state`). Only ordinary Python bytecode caches are exempt. Keep the old install intact and choose a fresh directory if it cannot be verified; do not fabricate a manifest or delete your data to bypass this check. After a successful swap, old cleanup removes only verified package files and allowed bytecode caches, leaving any remaining content in the backup.

Commercial Windows portable builds automatically update only from the matching commercial ZIP (Full or Lite). If that asset is missing, or if you use a commercial Setup installation, upgrade manually with a matching sprite-free package. Do not substitute a standard asset. Commercial archives include `edition.txt` and are checked for sprite WebPs.

For an offline mirror, set `HYPERADE_RELEASE_BASE_URL` to the directory URL containing `SHA256SUMS.txt` and the release archives (for example, `file:///tmp/hyperade-release` or `file:///C:/releases/hyperade`). On Windows, `-BaseUrl` overrides the environment value. The installer uses that URL as-is; it does not append a tag directory. Use an explicit tag if a partial mirror's filenames are ambiguous.

## Check the download before extracting or running it

The Release workflow writes `SHA256SUMS.txt` for all eight payloads and rechecks it before uploading. Each installer requires a single exact checksum entry for its selected archive, checks the downloaded bytes before extraction, and leaves an existing installation untouched on a mismatch. For a manual download, compare the output of one of these commands with the exact filename's row in `SHA256SUMS.txt`:

```sh
shasum -a 256 'HyperADE-<tag>-commercial-portable.tar.gz'  # or sha256sum on Linux
```

```powershell
Get-FileHash -Algorithm SHA256 -LiteralPath 'HyperADE-<tag>-win-x64-commercial-full.zip'
```

The checksum detects altered or incomplete downloads; it is not a signature. Get the script, archive, and checksum from a source you trust.

## Package manager submission starters

These are templates, not published entries. Replace `<tag>` and `<version>` with the values for a published release and `<SHA256>` with the 64-digit hash for that **exact** filename. Test clean installation, launch, and upgrade before submission. Check each repository's rules for redistributing the selected asset and keep its notices.

### WinGet — standard Full Setup

Start with the [Microsoft WinGet manifest guide](https://learn.microsoft.com/windows/package-manager/package/manifest). This template points at the standard Setup EXE, which includes non-commercial artwork; do not submit that asset to a channel whose terms require commercial reuse. Use `winget validate --manifest <path>` after filling in the template.

```yaml
PackageIdentifier: M47E1.HyperADE
PackageVersion: <version>
PackageLocale: en-US
Publisher: HyperADE
PackageName: HyperADE
PackageUrl: https://github.com/M47E1/HyperADE
License: MIT (source); separate terms apply to optional artwork
LicenseUrl: https://github.com/M47E1/HyperADE/blob/<tag>/THIRD_PARTY_NOTICES.md
ShortDescription: Local gateway and desktop console for coding agents
InstallerType: inno
Scope: user
Installers:
  - Architecture: x64
    InstallerUrl: https://github.com/M47E1/HyperADE/releases/download/<tag>/HyperADE-<version>-win-x64-Full-Setup.exe
    InstallerSha256: <SHA256>
ManifestType: singleton
ManifestVersion: 1.6.0
```

### Scoop — commercial Full ZIP

Use the [Scoop app manifest guide](https://github.com/ScoopInstaller/Scoop/wiki/App-Manifests). Test from a local bucket or a saved `hyperade.json`. The WebView2 Evergreen Runtime still needs to be present.

```json
{
  "version": "<version>",
  "description": "Local gateway and desktop console for coding agents",
  "homepage": "https://github.com/M47E1/HyperADE",
  "license": "MIT",
  "architecture": {
    "64bit": {
      "url": "https://github.com/M47E1/HyperADE/releases/download/<tag>/HyperADE-<tag>-win-x64-commercial-full.zip",
      "hash": "<SHA256>",
      "extract_dir": "HyperADE-win-x64-commercial-full"
    }
  },
  "shortcuts": [["HyperADEShell.exe", "HyperADE"]]
}
```

### Homebrew tap — commercial portable tarball

Start with a tap formula (`Formula/hyperade.rb`) and the [Homebrew Formula Cookbook](https://docs.brew.sh/Formula-Cookbook). The wrapper uses the formula's Python and leaves the bundled `web-dist/` next to `hyperade.py`. Run `brew audit` and `brew test` against the filled-in formula in the tap.

```ruby
class Hyperade < Formula
  desc "Local gateway for coding agents"
  homepage "https://github.com/M47E1/HyperADE"
  url "https://github.com/M47E1/HyperADE/releases/download/<tag>/HyperADE-<tag>-commercial-portable.tar.gz"
  version "<version>"
  sha256 "<SHA256>"
  license "MIT"

  depends_on "python@3.12"

  def install
    libexec.install Dir["*"]
    (bin/"hyperade").write <<~SH
      #!/bin/sh
      exec "#{Formula["python@3.12"].opt_bin}/python3.12" -I "#{libexec}/hyperade.py" "$@"
    SH
  end

  test do
    assert_match "usage:", shell_output("#{bin}/hyperade --help")
  end
end
```
