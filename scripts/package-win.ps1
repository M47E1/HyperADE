[CmdletBinding()]
param([switch]$Commercial)

$ErrorActionPreference = 'Stop'
$root = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..')).Path
$web = Join-Path $root 'packages/web-ui'
$dist = Join-Path $root 'dist'
$target = Join-Path $dist 'HyperADE-win-x64'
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
        if ($child.Name -match '^(tests|__pycache__|node_modules|data|\.git|\.venv)$' -or
            $child.Name -match '^((nodes|notify|peers|workspaces)\.json|\.env(\..*)?|state_5\.sqlite.*)$|\.(py[co]|token|key|pem|pfx|part)$') { continue }
        if ($child.Attributes -band [IO.FileAttributes]::ReparsePoint) { throw "Linked build input: $($child.FullName)" }
        $out = Join-Path $Destination $child.Name
        if ($child.PSIsContainer) { Copy-CleanTree $child.FullName $out }
        else { Copy-Item -LiteralPath $child.FullName -Destination $out }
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
& dotnet build (Join-Path $root 'packages/desktop-shell-win/HyperADEShell.csproj') -c Release -o $stage
if ($LASTEXITCODE -ne 0) { throw "Desktop shell build failed. Build output: $stage" }
foreach ($file in 'HyperADEShell.exe', 'HyperADEShell.dll', 'HyperADEShell.deps.json',
                  'HyperADEShell.runtimeconfig.json', 'Microsoft.Web.WebView2.Core.dll', 'Microsoft.Web.WebView2.Wpf.dll') {
    if (-not (Test-Path -LiteralPath (Join-Path $stage $file) -PathType Leaf)) { throw "Missing build output: $file" }
}
if (-not (Get-ChildItem -LiteralPath $stage -Recurse -File -Filter 'WebView2Loader.dll')) {
    throw 'Missing WebView2Loader.dll.'
}
foreach ($doc in Get-ChildItem -LiteralPath $stage -File -Filter 'Microsoft.Web.WebView2.*.xml') {
    Remove-Item -LiteralPath $doc.FullName
}
foreach ($name in 'LICENSE', 'THIRD_PARTY_NOTICES.md') {
    $doc = Get-Item -LiteralPath (Join-Path $root $name) -Force
    if ($doc.PSIsContainer -or ($doc.Attributes -band [IO.FileAttributes]::ReparsePoint) -or !$doc.Length) {
        throw "Invalid distribution notice: $name"
    }
    Copy-Item -LiteralPath $doc.FullName -Destination (Join-Path $stage $name)
}

$packages = Join-Path $root 'packages'
$imports = @(Get-ChildItem -LiteralPath $packages -Directory) +
           @(Get-ChildItem -LiteralPath (Join-Path $packages 'adapters') -Directory)
foreach ($package in $imports) {
    if ($package.Attributes -band [IO.FileAttributes]::ReparsePoint) { throw "Linked package: $($package.FullName)" }
    foreach ($module in Get-ChildItem -LiteralPath $package.FullName -Directory -Filter 'hyperade_*') {
        if (-not (Test-Path -LiteralPath (Join-Path $module.FullName '__init__.py') -PathType Leaf)) { continue }
        Copy-CleanTree $module.FullName (Join-Path $stage ('hub/' + $module.Name))
    }
}
if (-not (Test-Path -LiteralPath (Join-Path $stage 'hub/hyperade_hub_gateway/__main__.py') -PathType Leaf)) {
    throw 'Missing bundled hub.'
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

@'
[CmdletBinding()]
param([switch]$Demo)
$ErrorActionPreference = 'Stop'
$arguments = @()
if ($Demo) { $arguments += '--demo' }
& (Join-Path $PSScriptRoot 'HyperADEShell.exe') @arguments
'@ | Set-Content -LiteralPath (Join-Path $stage 'Start-HyperADE.ps1') -Encoding Ascii

# Move only this build's staging directory; never delete or merge prior output.
$resolvedStage = (Resolve-Path -LiteralPath $stage).Path
if ((Split-Path -Parent $resolvedStage) -ne $distItem.FullName -or
    (Split-Path -Parent $target) -ne $distItem.FullName -or
    (Test-Path -LiteralPath $target)) { throw 'Output paths changed during the build.' }
[IO.Directory]::Move($resolvedStage, $target)
$size = (Get-ChildItem -LiteralPath $target -Recurse -File -Force | Measure-Object -Property Length -Sum).Sum
Write-Host ('Portable package: {0} ({1:N2} MiB; {2:N0} bytes)' -f $target, ($size / 1MB), $size)
Write-Host 'Requires Python 3.10+, .NET 8 Desktop Runtime x64 and WebView2 Evergreen Runtime.'
