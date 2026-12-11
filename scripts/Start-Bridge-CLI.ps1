# Launch the standalone, self-contained Gemini Web Bridge CLI (zero external agy.exe dependency).

$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
$ConfigPath = Join-Path $Root "config.json"
$ExampleConfigPath = Join-Path $Root "config.example.json"
if (-not (Test-Path $ConfigPath) -and (Test-Path $ExampleConfigPath)) {
    Copy-Item -Path $ExampleConfigPath -Destination $ConfigPath
}
$VenvPython = Join-Path $Root "venv\Scripts\python.exe"

$cfg = Get-Content -Raw -Encoding UTF8 $ConfigPath | ConvertFrom-Json
$bridgeHost = if ($cfg.host) { [string]$cfg.host } else { "127.0.0.1" }
$bridgePort = if ($cfg.port) { [int]$cfg.port } else { 18765 }
$baseUrl = "http://${bridgeHost}:${bridgePort}"

# Ensure bridge daemon is running
$healthy = $false
try {
    $req = [System.Net.WebRequest]::Create("${baseUrl}/api/health")
    $req.Proxy = [System.Net.GlobalProxySelection]::GetEmptyWebProxy()
    $req.Timeout = 1500
    $resp = $req.GetResponse()
    if ([int]$resp.StatusCode -eq 200) { $healthy = $true }
    $resp.Close()
} catch {
    $healthy = $false
}

if (-not $healthy) {
    & (Join-Path $Root "scripts\Start-Engine.ps1") -SkipBrowser
}

$env:GEMINI_BRIDGE_ROOT = $Root
$env:PYTHONPATH = "$Root$([IO.Path]::PathSeparator)$env:PYTHONPATH"
$env:PYTHONUTF8 = "1"
& $VenvPython -m bridge.cli @args
exit $LASTEXITCODE
