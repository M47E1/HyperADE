[CmdletBinding()]
param([switch]$Commercial, [switch]$Standalone, [string]$PythonEmbedZip, [string]$OutputName)

$ErrorActionPreference = 'Stop'
if ($PythonEmbedZip -and !$Standalone) { throw '-PythonEmbedZip requires -Standalone.' }
$edition = if ($Standalone) { 'full' } else { 'lite' }
if (!$OutputName) {
    $OutputName = if ($Commercial) { "HyperADE-win-x64-commercial-$edition" }
                  elseif ($Standalone) { 'HyperADE-win-x64-full' }
                  else { 'HyperADE-win-x64' }
}
if ($OutputName -cnotmatch '\A[A-Za-z0-9][A-Za-z0-9_-]{0,79}\z') { throw 'Expected a plain output folder name.' }
$root = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..')).Path
$web = Join-Path $root 'packages/web-ui'
$dist = Join-Path $root 'dist'
$target = Join-Path $dist $OutputName
if (-not (Test-Path -LiteralPath $dist)) { $null = New-Item -ItemType Directory -Path $dist }
$distItem = Get-Item -LiteralPath $dist -Force
if (-not $distItem.PSIsContainer -or ($distItem.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
    throw "Not a plain output directory: $dist"
}
if (Test-Path -LiteralPath $target) {
    throw "Move the existing portable folder before rebuilding: $target"
}

function Copy-CleanTree($Source, $Destination) {
    $item = Get-Item -LiteralPath $Source -Force
    if ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) { throw "Linked build input: $Source" }
    $null = New-Item -ItemType Directory -Path $Destination -Force
    foreach ($child in Get-ChildItem -LiteralPath $Source -Force) {
        $name = $child.Name.TrimEnd(' .')
        if ($name -match '^(tests|__pycache__|node_modules|data|web-ui|desktop-shell-win|ts|\.git|\.venv|\.ssh|\.gnupg|\.hyperade-private)$' -or
            $name -match '^(nodes|ssh-nodes|notify|peers|workspaces|setup|bridge|tracker|channels|secrets|automations-secrets|stt|auth|\.?credentials|oauth_creds)\.json$' -or
            $name -match '^(\.(claude|codex)(\.json)?|\.env(\..*)?|\.hyperade-drop-.*\.(part\.meta|tmp)|hyperade-node\.pyz(\.sha256)?)$' -or
            $name -match '^state\.db|\.sqlite|\.(py[co]|token|key|pem|pfx|part|db(-wal|-shm)?)$') { continue }
        if ($child.Attributes -band [IO.FileAttributes]::ReparsePoint) { throw "Linked build input: $($child.FullName)" }
        $out = Join-Path $Destination $child.Name
        if ($child.PSIsContainer) { Copy-CleanTree $child.FullName $out }
        else { Copy-Item -LiteralPath $child.FullName -Destination $out }
    }
}

function Copy-EmbeddedPython($Stage, $Zip) {
    $expected = '4acbed6dd1c744b0376e3b1cf57ce906f9dc9e95e68824584c8099a63025a3c3'
    $download = !$Zip
    if ($download) { $Zip = Join-Path $Stage 'python-3.12.10-embed-amd64.zip' }
    try {
        if ($download) {
            Invoke-WebRequest -UseBasicParsing -Uri 'https://www.python.org/ftp/python/3.12.10/python-3.12.10-embed-amd64.zip' -OutFile $Zip
        }
        if ((Get-FileHash -LiteralPath $Zip -Algorithm SHA256).Hash -ne $expected) {
            throw 'Python 3.12.10 Embeddable AMD64 SHA-256 mismatch.'
        }
        $python = Join-Path $Stage 'python'
        Expand-Archive -LiteralPath $Zip -DestinationPath $python
        foreach ($file in 'python.exe', 'python312.zip', 'python312._pth', 'LICENSE.txt', '_sqlite3.pyd', 'sqlite3.dll') {
            if (!(Test-Path -LiteralPath (Join-Path $python $file) -PathType Leaf)) { throw "Missing embedded Python file: $file" }
        }
        $paths = @(Get-Content -LiteralPath (Join-Path $python 'python312._pth') |
            ForEach-Object { $_.Trim() } | Where-Object { $_ -and !($_.StartsWith('#')) })
        if (($paths -join '|') -cne 'python312.zip|.' -or (Get-ChildItem -LiteralPath $python -Directory -Force)) {
            throw 'Embedded Python must retain the original stdlib-only search path.'
        }
        Add-Content -LiteralPath (Join-Path $Stage 'THIRD_PARTY_NOTICES.md') -Encoding utf8 -Value @(
            '', '## Python (Windows Full package)', '',
            'Python 3.12.10 Embeddable AMD64 is redistributed unchanged. See [Python license](python/LICENSE.txt).'
        )
    } finally {
        if ($download -and (Test-Path -LiteralPath $Zip)) { Remove-Item -LiteralPath $Zip }
    }
}

Push-Location -LiteralPath $web
try {
    $priorMode = $env:HYPERADE_COMMERCIAL
    $env:HYPERADE_COMMERCIAL = if ($Commercial) { '1' } else { '0' }
    & npm.cmd run build
    if ($LASTEXITCODE -ne 0) { throw 'Web UI build failed. Install the web build dependencies on the build host first.' }
}
finally { $env:HYPERADE_COMMERCIAL = $priorMode; Pop-Location }
if (-not (Test-Path -LiteralPath (Join-Path $web 'dist/index.html') -PathType Leaf)) {
    throw 'The web build did not produce dist/index.html.'
}

$stage = Join-Path $dist ('.HyperADE-win-x64-' + [guid]::NewGuid().ToString('N'))
$project = Join-Path $root 'packages/desktop-shell-win/HyperADEShell.csproj'
if ($Standalone) {
    # Publish also builds to OutDir before copying to -o; never write the live bin directory.
    $build = Join-Path $stage '.build'
    & dotnet publish $project -c Release -r win-x64 --self-contained true -o $stage "-p:OutDir=$build/"
    if ($LASTEXITCODE -ne 0) { throw "Desktop shell publish failed. Build output: $stage" }
    if ((Split-Path -Parent (Resolve-Path -LiteralPath $build).Path) -ne $stage) { throw 'Invalid intermediate output path.' }
    Remove-Item -LiteralPath $build -Recurse -Force
} else {
    & dotnet build $project -c Release -o $stage
    if ($LASTEXITCODE -ne 0) { throw "Desktop shell build failed. Build output: $stage" }
}
foreach ($file in 'HyperADEShell.exe', 'HyperADEShell.dll', 'HyperADEShell.deps.json',
                  'HyperADEShell.runtimeconfig.json', 'Microsoft.Web.WebView2.Core.dll', 'Microsoft.Web.WebView2.Wpf.dll') {
    if (-not (Test-Path -LiteralPath (Join-Path $stage $file) -PathType Leaf)) { throw "Missing build output: $file" }
}
# WebView2 loads the native DLL beside the shell, even when the SDK also stages a RID copy.
$loader = Join-Path $stage 'WebView2Loader.dll'
$runtimeLoader = Join-Path $stage 'runtimes/win-x64/native/WebView2Loader.dll'
$hasRuntimeLoader = Test-Path -LiteralPath $runtimeLoader -PathType Leaf
if ($hasRuntimeLoader -and !(Test-Path -LiteralPath $loader)) {
    Copy-Item -LiteralPath $runtimeLoader -Destination $loader
}
if (!(Test-Path -LiteralPath $loader -PathType Leaf) -or !(Get-Item -LiteralPath $loader).Length) {
    throw 'Missing or empty WebView2Loader.dll at the application root.'
}
if (!$Standalone -and $hasRuntimeLoader -and
    (Get-FileHash -LiteralPath $loader -Algorithm SHA256).Hash -eq (Get-FileHash -LiteralPath $runtimeLoader -Algorithm SHA256).Hash) {
    Remove-Item -LiteralPath $runtimeLoader
    foreach ($relative in 'runtimes/win-x64/native', 'runtimes/win-x64', 'runtimes') {
        $dir = Join-Path $stage $relative
        if (Get-ChildItem -LiteralPath $dir -Force) { break }
        [IO.Directory]::Delete($dir)
    }
}
foreach ($doc in Get-ChildItem -LiteralPath $stage -Recurse -File | Where-Object Extension -In '.xml', '.pdb') {
    Remove-Item -LiteralPath $doc.FullName
}
foreach ($name in 'LICENSE', 'THIRD_PARTY_NOTICES.md') {
    $doc = Get-Item -LiteralPath (Join-Path $root $name) -Force
    if ($doc.PSIsContainer -or ($doc.Attributes -band [IO.FileAttributes]::ReparsePoint) -or !$doc.Length) {
        throw "Invalid distribution notice: $name"
    }
    Copy-Item -LiteralPath $doc.FullName -Destination (Join-Path $stage $name)
}
if ($Standalone) {
    if (!(Test-Path -LiteralPath (Join-Path $stage 'coreclr.dll') -PathType Leaf) -or
        !(Test-Path -LiteralPath (Join-Path $stage 'PresentationFramework.dll') -PathType Leaf)) {
        throw 'Missing self-contained .NET Desktop runtime.'
    }
    Copy-EmbeddedPython $stage $PythonEmbedZip
}

$packages = Join-Path $root 'packages'
$adapterRoot = Join-Path $packages 'adapters'
$adapterStage = Join-Path $stage '.adapters'
$imports = @(Get-ChildItem -LiteralPath $packages -Directory) +
           @(Get-ChildItem -LiteralPath $adapterRoot -Directory)
foreach ($package in $imports) {
    if ($package.Attributes -band [IO.FileAttributes]::ReparsePoint) { throw "Linked package: $($package.FullName)" }
    foreach ($module in Get-ChildItem -LiteralPath $package.FullName -Directory -Filter 'hyperade_*') {
        if (-not (Test-Path -LiteralPath (Join-Path $module.FullName '__init__.py') -PathType Leaf)) { continue }
        $moduleRoot = if (!$Standalone -and $package.Parent.FullName -eq $adapterRoot) { $adapterStage } else { Join-Path $stage 'hub' }
        Copy-CleanTree $module.FullName (Join-Path $moduleRoot $module.Name)
    }
}
if (!$Standalone) {
    # The bundled adapter packages contain only importable Python modules.
    # Keep all of them in the Lite build via Python's standard zip importer.
    $modules = @(Get-ChildItem -LiteralPath $adapterStage -Directory).FullName
    Compress-Archive -LiteralPath $modules -DestinationPath (Join-Path $stage 'hub/adapters.zip') -CompressionLevel Optimal
    if ((Split-Path -Parent (Resolve-Path -LiteralPath $adapterStage).Path) -ne $stage) { throw 'Invalid adapter staging path.' }
    Remove-Item -LiteralPath $adapterStage -Recurse -Force
}
foreach ($entry in 'hyperade_hub_gateway/__main__.py', 'hyperade_ops_dx/launcher.py', 'hyperade_ops_dx/updater.py',
                    'hyperade_state_store/__init__.py',
                    'hyperade_mcp_server/__main__.py', 'hyperade_mcp_server/server.py', 'hyperade_mcp_server/tools.py') {
    if (!(Test-Path -LiteralPath "$stage/hub/$entry" -PathType Leaf)) { throw "Missing bundled entry: $entry" }
}
$pyz = Join-Path $stage 'hub/hyperade_hub_gateway/hyperade-node.pyz'
& python -B -S -X utf8 (Join-Path $PSScriptRoot 'build_node_pyz.py') --output $pyz
if ($LASTEXITCODE) { throw 'SSH node archive build failed.' }
$digest = [IO.File]::ReadAllText("$pyz.sha256")
if ($digest -cnotmatch '\A[0-9a-f]{64}\n\z' -or
    (Get-FileHash -LiteralPath $pyz -Algorithm SHA256).Hash -ne $digest.TrimEnd()) {
    throw 'SSH node archive SHA-256 mismatch.'
}
Copy-CleanTree (Join-Path $web 'dist') (Join-Path $stage 'web-dist')
$sprites = Join-Path $stage 'web-dist/theme/sprites'
if ($Commercial) {
    if (Test-Path -LiteralPath $sprites) { throw 'Commercial packages must not include sprite assets.' }
} else {
    if (-not (Test-Path -LiteralPath $sprites -PathType Container) -or
        @(Get-ChildItem -LiteralPath $sprites -File -Filter '*.webp').Count -ne 28 -or
        -not (Test-Path -LiteralPath (Join-Path $sprites 'LICENSE.md') -PathType Leaf)) {
        throw 'Standard packages must include all 28 non-commercial sprites and their license.'
    }
}
[ordered]@{ edition = $edition; commercial = [bool]$Commercial } | ConvertTo-Json -Compress |
    Set-Content -LiteralPath (Join-Path $stage 'manifest.json') -Encoding ascii

@'
[CmdletBinding()]
param([switch]$Demo)
$ErrorActionPreference = 'Stop'
$arguments = @()
if ($Demo) { $arguments += '--demo' }
& (Join-Path $PSScriptRoot 'HyperADEShell.exe') @arguments
'@ | Set-Content -LiteralPath (Join-Path $stage 'Start-HyperADE.ps1') -Encoding Ascii

@'
[CmdletBinding()]
param()
$ErrorActionPreference = 'Stop'
$exe = Join-Path $PSScriptRoot 'HyperADEShell.exe'
if (!(Test-Path -LiteralPath $exe -PathType Leaf)) { throw "Missing desktop shell: $exe" }
$desktop = [Environment]::GetFolderPath([Environment+SpecialFolder]::DesktopDirectory)
if (![IO.Path]::IsPathRooted($desktop)) { throw 'Desktop directory not found.' }
$icon = Join-Path $PSScriptRoot 'hyperade.ico'
if (!(Test-Path -LiteralPath $icon -PathType Leaf)) { $icon = $exe }
$shell = New-Object -ComObject WScript.Shell
$path = Join-Path $desktop 'HyperADE.lnk'
$link = $shell.CreateShortcut($path)
if ((Test-Path -LiteralPath $path) -and $link.TargetPath -ne $exe) {
    Write-Warning 'Keeping HyperADE.lnk: it points to another installation.'
    return
}
$link.TargetPath = $exe
$link.WorkingDirectory = $PSScriptRoot
$link.IconLocation = "$icon,0"
$link.Description = 'HyperADE'
$link.Save()
Write-Host 'HyperADE.lnk is ready on your desktop.'
'@ | Set-Content -LiteralPath (Join-Path $stage 'Create-DesktopShortcut.ps1') -Encoding Ascii

$size = (Get-ChildItem -LiteralPath $stage -Recurse -File -Force | Measure-Object -Property Length -Sum).Sum
if (!$Standalone -and $size -ge 6MB) { throw "Uncompressed Lite package must be smaller than 6 MiB: $size bytes." }
# Move only this build's staging directory; never delete or merge prior output.
$resolvedStage = (Resolve-Path -LiteralPath $stage).Path
if ((Split-Path -Parent $resolvedStage) -ne $distItem.FullName -or
    (Split-Path -Parent $target) -ne $distItem.FullName -or
    (Test-Path -LiteralPath $target)) { throw 'Output paths changed during the build.' }
[IO.Directory]::Move($resolvedStage, $target)
Write-Host ('Portable package: {0} ({1:N2} MiB; {2:N0} bytes)' -f $target, ($size / 1MB), $size)
if ($Standalone) { Write-Host 'Includes Python and .NET Desktop Runtime; uses the Windows WebView2 Evergreen Runtime.' }
else { Write-Host 'Requires Python 3.10+, .NET 8 Desktop Runtime x64 and WebView2 Evergreen Runtime.' }
