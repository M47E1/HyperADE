[CmdletBinding()]
param([switch]$Local, [switch]$Open)

$ErrorActionPreference = 'Stop'
$root = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '../..')).Path
$packages = Join-Path $root 'packages'
$mode = if ($Local) { 'local' } else { 'demo' }
$state = Join-Path $root "data/quickstart/$mode"
$oldPythonPath = $env:PYTHONPATH
$oldLocalAppData = $env:LOCALAPPDATA
$python = $env:HYPERADE_PYTHON
if (-not $python) { $python = (Get-Command python.exe -CommandType Application | Select-Object -First 1).Source }
$paths = @('hub-gateway', 'node-agent', 'protocol', 'loopback-auth', 'mesh-auth',
           'notify', 'git-diff', 'git-ops', 'state-store', 'qr-svg', 'ops-dx', 'ephemeral-worker',
           'drop-v2', 'artifact-sandbox', 'adapters/base', 'adapters/codex', 'adapters/claude-code',
           'adapters/acp', 'adapters/pi-rpc', 'adapters/dsh')
try {
    $env:PYTHONPATH = ($paths | ForEach-Object { Join-Path $packages $_ }) -join [IO.Path]::PathSeparator
    $env:LOCALAPPDATA = $state
    if ($Open) {
        & $python -B -X utf8 -S -c "import sys, webbrowser; from hyperade_loopback_auth import browser_ticket; sys.exit(not webbrowser.open('http://127.0.0.1:18089/?ticket=' + browser_ticket()))"
    } else {
        $argsForHub = @('--listen', '127.0.0.1:18089', '--data-dir', $state)
        if (-not $Local) { $argsForHub += '--demo' }
        $web = Join-Path $packages 'web-ui/dist'
        if (Test-Path -LiteralPath (Join-Path $web 'index.html') -PathType Leaf) { $argsForHub += @('--web-dist', $web) }
        Write-Host "Starting HyperADE ($mode) on http://127.0.0.1:18089/; run this script with -Open in a second terminal."
        & $python -B -X utf8 -S -m hyperade_hub_gateway @argsForHub
    }
    exit $LASTEXITCODE
} finally {
    $env:PYTHONPATH = $oldPythonPath
    $env:LOCALAPPDATA = $oldLocalAppData
}
