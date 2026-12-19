[CmdletBinding()]
param(
    [ValidateSet('full', 'lite')][string]$Edition = 'lite',
    [switch]$Commercial,
    [string]$Version,
    [string]$InstallDir = (Join-Path $env:LOCALAPPDATA 'HyperADE\app'),
    [switch]$SkipShortcut
)
$ErrorActionPreference = 'Stop'

function Read-Edition($App) {
    foreach ($file in 'HyperADEShell.exe', 'web-dist\index.html', 'hub\hyperade_hub_gateway\__main__.py',
                      'hub\hyperade_ops_dx\launcher.py', 'hub\hyperade_ops_dx\updater.py') {
        if (!(Test-Path -LiteralPath "$App\$file" -PathType Leaf)) { throw "Incomplete HyperADE app: $App" }
    }
    foreach ($path in '.git', 'unins000.exe', 'hub-data') {
        if (Test-Path -LiteralPath "$App\$path") { throw "Not a portable application directory: $App" }
    }
    $raw = Get-Content -LiteralPath "$App\manifest.json" -Raw
    $marker = $raw | ConvertFrom-Json
    $full = $marker.edition -ceq 'full'
    $sprites = "$App\web-dist\theme\sprites"
    # Round-trip the small two-field marker: ConvertFrom-Json alone keeps the last duplicate.
    if ($marker.edition -cnotin 'full', 'lite' -or $marker.commercial -isnot [bool] -or
        ($raw -creplace '\s') -cne ($marker | ConvertTo-Json -Compress) -or
        ($marker.PSObject.Properties.Name | Sort-Object) -join ',' -cne 'commercial,edition' -or
        (Test-Path -LiteralPath "$App\python") -ne $full -or
        (Test-Path -LiteralPath "$App\python\python.exe" -PathType Leaf) -ne $full -or
        (Test-Path -LiteralPath "$App\coreclr.dll" -PathType Leaf) -ne $full -or
        ($marker.commercial -and (Test-Path -LiteralPath $sprites)) -or
        (!$marker.commercial -and !(Test-Path -LiteralPath "$sprites\LICENSE.md" -PathType Leaf))) {
        throw "Invalid or conflicting edition markers: $App"
    }
    return $marker
}

function Assert-Unlinked($Item) {
    $attributes = $Item.Attributes  # -1 for a path that does not yet exist.
    if ($attributes -ne -1 -and ($attributes -band [IO.FileAttributes]::ReparsePoint)) {
        throw 'Refusing to install through a linked path.'
    }
}

$path = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($InstallDir).TrimEnd('\')
if ($path -notmatch '^[a-z]:\\' -or $path -match '[. ](\\|$)') { throw 'Expected a plain local installation path.' }
$dir = [IO.DirectoryInfo]::new($path)
$InstallDir = $dir.FullName
$data = [IO.DirectoryInfo]::new((Join-Path $env:LOCALAPPDATA 'HyperADE')).FullName
$ignoreCase = [StringComparison]::OrdinalIgnoreCase
if ($InstallDir -ne "$data\app" -and ($InstallDir -eq $data -or
    $InstallDir.StartsWith("$data\", $ignoreCase) -or $data.StartsWith("$InstallDir\", $ignoreCase))) {
    throw 'Only the app subdirectory may be installed inside the HyperADE data directory.'
}
# Match the desktop updater: no component may redirect writes through a junction or symlink.
for ($part = $dir; $part; $part = $part.Parent) {
    if ($part.Name -eq 'hub-data' -or $part.FullName -in "$HOME\.codex", "$HOME\.claude") {
        throw 'Refusing to install in a protected data directory.'
    }
    Assert-Unlinked $part
}
$lockFile = [IO.FileInfo]::new("$InstallDir.install.lock")
Assert-Unlinked $lockFile
$parent = $dir.Parent.FullName
$null = [IO.Directory]::CreateDirectory($parent)
$lock = $lockFile.Open('OpenOrCreate', 'Write', 'None')
$work = Join-Path $parent ('.hyperade-' + [guid]::NewGuid().ToString('N'))
try {
    $existing = Test-Path -LiteralPath $InstallDir
    if ($existing) {
        $old = Read-Edition $InstallDir
        if (!$PSBoundParameters.ContainsKey('Edition')) { $Edition = $old.edition }
        if (!$PSBoundParameters.ContainsKey('Commercial')) { $Commercial = $old.commercial }
    }
    if (!$PSBoundParameters.ContainsKey('Version')) {
        $Version = (Invoke-RestMethod -UseBasicParsing -Uri 'https://api.github.com/repos/M47E1/HyperADE/releases/latest').tag_name
    }
    if ($Version -cnotmatch '\Av[A-Za-z0-9._+-]+\z' -or $Version.EndsWith('.')) { throw 'Expected a tag such as v1.0.0.' }
    $kind = $Edition.ToLowerInvariant()
    if ($Commercial) { $kind = "commercial-$kind" }
    $name = "HyperADE-$Version-win-x64-$kind.zip"
    $base = "https://github.com/M47E1/HyperADE/releases/download/$Version"
    $null = New-Item -ItemType Directory -Path $work
    Invoke-WebRequest -UseBasicParsing -Uri "$base/SHA256SUMS.txt" -OutFile "$work\SHA256SUMS.txt"
    $pattern = '\A([0-9a-fA-F]{64})[ \t]+\*?' + [regex]::Escape($name) + '\z'
    $hashes = @(foreach ($line in Get-Content -LiteralPath "$work\SHA256SUMS.txt") {
        if ($line -cmatch $pattern) { $Matches[1] }
    })
    if ($hashes.Count -ne 1) { throw "Missing or duplicate SHA-256 for $name." }
    $zip = "$work\$name"
    Invoke-WebRequest -UseBasicParsing -Uri "$base/$name" -OutFile $zip
    if ((Get-FileHash -LiteralPath $zip -Algorithm SHA256).Hash -ne $hashes[0]) { throw "SHA-256 mismatch for $name." }

    Add-Type -AssemblyName System.IO.Compression.FileSystem
    [IO.Compression.ZipFile]::ExtractToDirectory($zip, "$work\unpacked")
    $folder = if ($kind -eq 'lite') { 'HyperADE-win-x64' } else { "HyperADE-win-x64-$kind" }
    $incoming = "$work\unpacked\$folder"
    $new = Read-Edition $incoming
    if ($new.edition -ne $Edition -or $new.commercial -ne [bool]$Commercial) { throw 'Downloaded the wrong edition.' }

    $backup = "$InstallDir.previous-$([guid]::NewGuid().ToString('N'))"
    if ($existing) { [IO.Directory]::Move($InstallDir, $backup) }
    try { [IO.Directory]::Move($incoming, $InstallDir) }
    catch {
        if ($existing) { [IO.Directory]::Move($backup, $InstallDir) }
        throw
    }
    Write-Host "Installed $name in $InstallDir"
    if (!$SkipShortcut) {
        try {
            $shell = New-Object -ComObject WScript.Shell
            $link = Join-Path ($shell.SpecialFolders.Item('Desktop')) 'HyperADE.lnk'
            if ((Test-Path -LiteralPath $link) -and $shell.CreateShortcut($link).TargetPath -ne "$InstallDir\HyperADEShell.exe") {
                Write-Warning 'Keeping HyperADE.lnk: it points to another installation.'
            } else {
                & "$InstallDir\Create-DesktopShortcut.ps1"
            }
        } catch { Write-Warning "Could not create the optional desktop shortcut: $_" }
    }
} finally {
    $lock.Dispose()
    if (Test-Path -LiteralPath $work) { Remove-Item -LiteralPath $work -Recurse -Force }
}
