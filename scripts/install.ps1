[CmdletBinding()]
param(
    [ValidateSet('full', 'lite')][string]$Edition = 'lite',
    [switch]$Commercial,
    [ValidatePattern('\Av[A-Za-z0-9._+-]*[A-Za-z0-9_+-]\z')][string]$Version,
    [string]$InstallDir,
    [switch]$SkipShortcut,
    [string]$BaseUrl = $env:HYPERADE_RELEASE_BASE_URL
)

$ErrorActionPreference = 'Stop'
$commercialExplicit = $PSBoundParameters.ContainsKey('Commercial')
$editionExplicit = $PSBoundParameters.ContainsKey('Edition')
if (!$InstallDir) { $InstallDir = Join-Path $env:LOCALAPPDATA 'Programs/HyperADE-portable' }
$provider = $null; $drive = $null
$absolute = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($InstallDir, [ref]$provider, [ref]$drive)
if ($provider.Name -ne 'FileSystem' -or $absolute -match '^\\\\[?.]\\') { throw 'InstallDir must be a normal filesystem path.' }
$target = [IO.Path]::GetFullPath($absolute)
$parent = [IO.Path]::GetDirectoryName($target.TrimEnd([char[]]'\/'))
if (!$parent -or $target -eq [IO.Path]::GetPathRoot($target)) { throw 'InstallDir cannot be a drive or share root.' }
$target = $target.TrimEnd([char[]]'\/')
$dataRoot = [IO.Path]::GetFullPath((Join-Path $env:LOCALAPPDATA 'HyperADE')).TrimEnd([char[]]'\/')

function Test-SameOrChild([string]$Path, [string]$Root) {
    return [string]::Equals($Path, $Root, [StringComparison]::OrdinalIgnoreCase) -or
        $Path.StartsWith($Root + [IO.Path]::DirectorySeparatorChar, [StringComparison]::OrdinalIgnoreCase)
}

function Assert-NoUserData([string]$Directory) {
    if (Get-ChildItem -LiteralPath $Directory -Force | Where-Object { $_.Name -in 'data', 'hub-data' } | Select-Object -First 1) {
        throw "User data in $Directory; move it to a safe location yourself or use another InstallDir."
    }
}

function Get-InstallInventory([string]$Directory) {
    $root = Get-Item -LiteralPath $Directory -Force
    if (!$root.PSIsContainer -or ($root.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
        throw "Expected a plain installation directory: $Directory"
    }
    Assert-NoUserData $Directory
    $manifest = Join-Path $Directory 'manifest.json'
    if (!(Test-Path -LiteralPath $manifest)) {
        throw "Missing manifest.json in $Directory; keep this directory and install separately."
    }
    $item = Get-Item -LiteralPath $manifest -Force
    if ($item.PSIsContainer -or ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) -or $item.Length -gt 4MB) {
        throw "Invalid manifest.json in $Directory"
    }
    $stamp = (Get-FileHash -LiteralPath $manifest -Algorithm SHA256).Hash
    $doc = Get-Content -LiteralPath $manifest -Encoding UTF8 -Raw | ConvertFrom-Json
    if ($doc.commercial -isnot [bool] -or $doc.files -isnot [array] -or !$doc.files.Count) {
        throw "Invalid manifest.json in $Directory"
    }
    $files = [Collections.Generic.Dictionary[string,object]]::new([StringComparer]::Ordinal)
    $folders = [Collections.Generic.HashSet[string]]::new([StringComparer]::Ordinal)
    $folded = [Collections.Generic.HashSet[string]]::new([StringComparer]::OrdinalIgnoreCase)
    $total = 0L
    foreach ($row in $doc.files) {
        if ($row.path -isnot [string] -or $row.sha256 -isnot [string] -or $row.sha256 -notmatch '\A[0-9a-f]{64}\z' -or
            ($row.size -isnot [int] -and $row.size -isnot [long]) -or $row.size -lt 0) {
            throw "Invalid manifest file row in $Directory"
        }
        $parts = $row.path.Split('/')
        if (@($parts | Where-Object { !$_ -or $_ -match '[. ]$|[\\:\x00-\x1f<>"|?*]' -or $_ -ieq '__pycache__' }).Count -or
            $parts[0] -in 'manifest.json', 'data', 'hub-data' -or !$folded.Add($row.path)) {
            throw "Unsafe or duplicate manifest path: $($row.path)"
        }
        $files.Add($row.path, $row)
        $total += $row.size
        for ($i = 1; $i -lt $parts.Length; $i++) { $null = $folders.Add(($parts[0..($i-1)] -join '/')) }
    }
    if (($doc.file_count -isnot [int] -and $doc.file_count -isnot [long]) -or $doc.file_count -ne $files.Count -or
        ($doc.total_bytes -isnot [int] -and $doc.total_bytes -isnot [long]) -or $doc.total_bytes -ne $total) {
        throw "Invalid manifest totals in $Directory"
    }

    $pending = [Collections.Generic.Stack[string]]::new()
    $seen = [Collections.Generic.HashSet[string]]::new([StringComparer]::Ordinal)
    $caches = [Collections.Generic.List[string]]::new()
    $visited = [Collections.Generic.List[string]]::new()
    $pending.Push('')
    while ($pending.Count) {
        $prefix = $pending.Pop()
        $folder = if ($prefix) { Join-Path $Directory $prefix } else { $Directory }
        $cache = ($prefix -csplit '/')[-1] -ceq '__pycache__'
        foreach ($child in Get-ChildItem -LiteralPath $folder -Force) {
            $name = if ($prefix) { "$prefix/$($child.Name)" } else { $child.Name }
            if ($child.Attributes -band [IO.FileAttributes]::ReparsePoint) { throw "Unexpected link or reparse point: $($child.FullName)" }
            if ($child.PSIsContainer -and !$cache -and ($folders.Contains($name) -or $child.Name -ceq '__pycache__')) {
                $pending.Push($name)
                $visited.Add($name)
            } elseif (!$child.PSIsContainer -and $name -ceq 'manifest.json') {
                continue
            } elseif (!$child.PSIsContainer -and $cache -and $child.Name.EndsWith('.pyc', [StringComparison]::Ordinal)) {
                $caches.Add($name)
            } elseif (!$child.PSIsContainer -and $files.ContainsKey($name)) {
                $row = $files[$name]
                if ($child.Length -ne $row.size -or (Get-FileHash -LiteralPath $child.FullName -Algorithm SHA256).Hash -ine $row.sha256) {
                    throw "File differs from manifest.json: $($child.FullName)"
                }
                $null = $seen.Add($name)
            } else { throw "Unlisted file or directory in ${Directory}: $name; keep it or install separately." }
        }
    }
    if ($seen.Count -ne $files.Count) { throw "Missing files from manifest.json in $Directory" }
    $marked = $files.ContainsKey('edition.txt')
    if ($marked -and ($files['edition.txt'].size -gt 32 -or (Get-Content -LiteralPath (Join-Path $Directory 'edition.txt') -Raw).Trim() -cne 'commercial')) {
        throw "Invalid edition.txt in $Directory"
    }
    return [pscustomobject]@{
        Stamp = $stamp; Commercial = $doc.commercial; Marked = $marked
        Edition = if ($files.ContainsKey('python/python.exe')) { 'full' } else { 'lite' }
        Files = @($files.Keys) + @($caches); Folders = @($visited | Sort-Object Length -Descending)
    }
}

function Assert-BackupEntry([string]$Path, [string]$Root, [bool]$IsDirectory) {
    for ($cursor = $Path; (Test-SameOrChild $cursor $Root); $cursor = [IO.Path]::GetDirectoryName($cursor)) {
        $item = Get-Item -LiteralPath $cursor -Force
        $expectDirectory = $IsDirectory -or $cursor -ne $Path
        if (($item.Attributes -band [IO.FileAttributes]::ReparsePoint) -or ($item.PSIsContainer -ne $expectDirectory)) {
            throw "Backup path is no longer plain: $cursor"
        }
    }
}

function Remove-PreviousPackage([string]$Directory, $Old) {
    try {
        $verified = Get-InstallInventory $Directory
        if ($verified.Stamp -cne $Old.Stamp) { throw 'manifest.json changed during upgrade.' }
        foreach ($relative in $verified.Files + @('manifest.json')) {
            $path = Join-Path $Directory $relative
            Assert-BackupEntry $path $Directory $false
            [IO.File]::Delete($path)
        }
        foreach ($relative in $verified.Folders + @('.')) {
            $path = [IO.Path]::GetFullPath((Join-Path $Directory $relative))
            Assert-BackupEntry $path $Directory $true
            [IO.Directory]::Delete($path, $false)
        }
    } catch { Write-Warning "Keeping backup at ${Directory}: $_" }
}

function Assert-InstallTarget([switch]$ParentOnly) {
    if ((Test-SameOrChild $target $dataRoot) -or (Test-SameOrChild $dataRoot $target)) {
        throw "InstallDir overlaps the HyperADE user data root ($dataRoot); choose another InstallDir."
    }
    $existing = $null
    for ($path = $target; $path; $path = [IO.Path]::GetDirectoryName($path)) {
        $name = [IO.Path]::GetFileName($path)
        if ($name -match '[. ]$|~[0-9]|:') { throw "Use a normal long directory name for InstallDir: $path" }
        if ($ParentOnly -and $path -eq $target) { continue }
        try { $item = Get-Item -LiteralPath $path -Force -ErrorAction Stop }
        catch [System.Management.Automation.ItemNotFoundException] { continue }
        if (!$item.PSIsContainer -or ($item.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
            throw "Not a plain installation directory: $path"
        }
        if ($path -eq $target) { $existing = $item }
    }
    if ($existing) {
        $old = Get-InstallInventory $target
        if (!(Test-Path -LiteralPath (Join-Path $target 'HyperADEShell.exe') -PathType Leaf) -or
            (Get-ChildItem -LiteralPath $target -Filter 'unins*.exe' -File | Select-Object -First 1)) {
            throw "InstallDir is not a portable HyperADE folder: $target"
        }
        return $old
    }
}

function Set-HyperadeShortcut([string]$Directory, [string]$Desktop = [Environment]::GetFolderPath([Environment+SpecialFolder]::DesktopDirectory)) {
    if (![IO.Path]::IsPathRooted($Desktop)) { throw 'Desktop directory not found.' }
    $exe = Join-Path $Directory 'HyperADEShell.exe'
    $icon = Join-Path $Directory 'hyperade.ico'
    if (!(Test-Path -LiteralPath $icon -PathType Leaf)) { $icon = $exe }
    $path = Join-Path $Desktop 'HyperADE.lnk'
    $existing = Get-Item -LiteralPath $path -Force -ErrorAction SilentlyContinue
    if ($existing -and ($existing.PSIsContainer -or ($existing.Attributes -band [IO.FileAttributes]::ReparsePoint))) {
        Write-Warning 'Existing HyperADE.lnk is not a plain shortcut; leaving it unchanged.'
        return
    }
    $shell = New-Object -ComObject WScript.Shell
    $link = $shell.CreateShortcut($path)
    if ($existing -and ![string]::Equals($link.TargetPath, $exe, [StringComparison]::OrdinalIgnoreCase)) {
        Write-Warning 'Existing HyperADE.lnk points to another target; leaving it unchanged.'
        return
    }
    $link.TargetPath = $exe
    $link.WorkingDirectory = $Directory
    $link.IconLocation = "$icon,0"
    $link.Description = 'HyperADE'
    $link.Save()
}

function Receive-Asset([string]$Base, [string]$Name, [string]$Destination) {
    $uri = [uri]($Base + '/' + [uri]::EscapeDataString($Name))
    if (!$uri.IsAbsoluteUri) { throw 'Expected an absolute release base URL.' }
    if ($uri.IsFile) {
        Copy-Item -LiteralPath $uri.LocalPath -Destination $Destination
    } elseif ($uri.Scheme -in 'https', 'http') {
        Invoke-WebRequest -UseBasicParsing -Uri $uri -OutFile $Destination -TimeoutSec 120
    } else { throw 'Expected an HTTP(S) or file release base URL.' }
}

function Remove-OwnedDirectory([string]$Directory, [string]$Parent) {
    if (!(Test-Path -LiteralPath $Directory)) { return }
    $item = Get-Item -LiteralPath $Directory -Force
    if (!$item.PSIsContainer -or ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) -or
        $item.FullName -ne $Directory -or $item.Parent.FullName.TrimEnd([char[]]'\/') -ne $Parent.TrimEnd([char[]]'\/')) {
        throw "Refusing to clean an unexpected directory: $Directory"
    }
    Remove-Item -LiteralPath $item.FullName -Recurse -Force
}

function Enter-InstallLock([string]$LockPath) {
    for ($attempt = 0; $attempt -le 10; $attempt++) {
        $item = Get-Item -LiteralPath $LockPath -Force -ErrorAction SilentlyContinue
        if ($item -and ($item.PSIsContainer -or ($item.Attributes -band [IO.FileAttributes]::ReparsePoint))) {
            throw "Not a plain HyperADE install lock file: $LockPath"
        }
        try { return [System.IO.File]::Open($LockPath, 'OpenOrCreate', 'ReadWrite', 'None') }
        catch [IO.IOException] {
            if ($attempt -eq 10) {
                throw "Could not acquire HyperADE install lock: $LockPath; wait for the other installer and retry. $_"
            }
            Start-Sleep -Seconds 1
        }
    }
}

function Install-Hyperade {
    $old = Assert-InstallTarget
    if ($old) {
        if (!$editionExplicit) { $Edition = $old.Edition }
        if ($old.Commercial -or $old.Marked) {
            if ($commercialExplicit -and !$Commercial) {
                throw 'Cannot replace a commercial install with -Commercial:$false; use -Commercial or another InstallDir.'
            }
            $Commercial = $true
        }
    }

    $releases = 'https://github.com/M47E1/HyperADE/releases'
    $base = if ($BaseUrl) { $BaseUrl.TrimEnd('/') }
            elseif ($Version) { "$releases/download/$([uri]::EscapeDataString($Version))" }
            else { "$releases/latest/download" }
    $platform = if ($Commercial) { 'win-x64-commercial' } else { 'win-x64' }
    $variant = "$platform-$($Edition.ToLowerInvariant())"
    $tagPattern = if ($Version) { [regex]::Escape($Version) } else { 'v[A-Za-z0-9._+-]*[A-Za-z0-9_+-]' }
    $rowPattern = "\A([A-Fa-f0-9]{64}) [ *](HyperADE-($tagPattern)-$variant\.zip)\z"

    $id = [guid]::NewGuid().ToString('N')
    $temp = (Get-Item -LiteralPath ([IO.Path]::GetTempPath()) -Force).FullName
    $download = Join-Path $temp "hyperade-download-$id"
    $null = New-Item -ItemType Directory -Path $download
    try {
        $sums = Join-Path $download 'SHA256SUMS.txt'
        Receive-Asset $base 'SHA256SUMS.txt' $sums
        $rows = @(foreach ($line in Get-Content -LiteralPath $sums) {
            $match = [regex]::Match($line, $rowPattern)
            if ($match.Success) { $match }
        })
        if ($rows.Count -ne 1) { throw 'Expected exactly one matching SHA-256 entry in SHA256SUMS.txt.' }
        $expected = $rows[0].Groups[1].Value
        $asset = $rows[0].Groups[2].Value
        $tag = $rows[0].Groups[3].Value
        if (!$BaseUrl) { $base = "$releases/download/$([uri]::EscapeDataString($tag))" }
        $archive = Join-Path $download $asset
        Receive-Asset $base $asset $archive
        if ((Get-FileHash -LiteralPath $archive -Algorithm SHA256).Hash -ine $expected) {
            throw "SHA-256 mismatch: $asset"
        }

        $stage = Join-Path $parent ".hyperade-install-$id"
        $previous = Join-Path $parent ".hyperade-previous-$id"
        $null = New-Item -ItemType Directory -Path $stage
        try {
            Add-Type -AssemblyName System.IO.Compression.FileSystem
            [IO.Compression.ZipFile]::ExtractToDirectory($archive, $stage)
            $folder = if ($Edition -eq 'full') { "HyperADE-$platform-full" } else { "HyperADE-$platform" }
            $payload = Join-Path $stage $folder
            foreach ($required in 'HyperADEShell.exe', 'web-dist/index.html') {
                if (!(Test-Path -LiteralPath (Join-Path $payload $required) -PathType Leaf)) {
                    throw "Missing Windows package file: $required"
                }
            }
            $incoming = Get-InstallInventory $payload
            if ($Edition -eq 'full' -and $incoming.Edition -ne 'full') { throw 'Requested a Full package, but the archive contains Lite.' }
            if ($incoming.Commercial -ne [bool]$Commercial -or $incoming.Marked -ne [bool]$Commercial) {
                throw 'Archive edition.txt and manifest.json must match the requested edition.'
            }
            if ($Commercial -and ($incoming.Files -match '(?:^|/)theme/sprites/.*\.webp\z')) {
                throw 'Commercial ZIP must have no sprite WebPs.'
            }
            $existing = Assert-InstallTarget
            if ($existing -and ($existing.Commercial -or $existing.Marked) -and !$Commercial) {
                throw 'Cannot replace a commercial install with a standard one; use -Commercial or another InstallDir.'
            }
            if ($existing -and !$editionExplicit -and $existing.Edition -eq 'full' -and $Edition -eq 'lite') {
                throw 'The installed edition changed to Full while preparing the update; rerun the installer.'
            }
            if ($existing) { [IO.Directory]::Move($target, $previous) }
            try {
                [IO.Directory]::Move($payload, $target)
            } catch {
                if ($existing) {
                    try { [IO.Directory]::Move($previous, $target) }
                    catch { throw "Update failed and could not restore the previous app. Backup: $previous. $_" }
                }
                throw
            }
            if ($existing) { Remove-PreviousPackage $previous $existing }
        } finally { Remove-OwnedDirectory $stage $parent }
    } finally { Remove-OwnedDirectory $download $temp }

    Write-Host "HyperADE installed in $target"
    Write-Host "Run: $(Join-Path $target 'HyperADEShell.exe')"
    if (!$SkipShortcut) {
        try { Set-HyperadeShortcut $target }
        catch { Write-Warning "HyperADE is installed, but the desktop shortcut could not be created: $_" }
    }
}

# Keep the sentinel in place: unlinking it after disposal can race the next owner.
Assert-InstallTarget -ParentOnly
$null = [IO.Directory]::CreateDirectory($parent)
$lockPath = Join-Path $parent ('.' + [IO.Path]::GetFileName($target) + '.hyperade-install.lock')
$lock = Enter-InstallLock $lockPath
try { Install-Hyperade }
finally { $lock.Dispose() }
