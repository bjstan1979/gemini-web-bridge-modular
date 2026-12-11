# Session-isolated launcher for existing local agy.exe pointed at Gemini Web Local Bridge.
# Never modifies ~/.gemini/config/* or ~/.gemini/antigravity-cli/settings.json.

$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
$ConfigPath = Join-Path $Root "config.json"
$SecretsPath = Join-Path $Root "secrets.json"
$SessionSettings = Join-Path $Root "agy-session-settings.json"
$AgyExe = Join-Path $env:LOCALAPPDATA "agy\bin\agy.exe"

if (-not (Test-Path $AgyExe)) {
    throw "agy.exe not found at $AgyExe"
}

$ExampleConfigPath = Join-Path $Root "config.example.json"
if (-not (Test-Path $ConfigPath) -and (Test-Path $ExampleConfigPath)) {
    Copy-Item -Path $ExampleConfigPath -Destination $ConfigPath
}
$cfg = Get-Content -Raw -Encoding UTF8 $ConfigPath | ConvertFrom-Json
$bridgeHost = if ($cfg.host) { [string]$cfg.host } else { "127.0.0.1" }
$bridgePort = if ($cfg.port) { [int]$cfg.port } else { 18765 }
$baseUrl = "http://${bridgeHost}:${bridgePort}"

# Ensure bridge daemon is running (without forcibly popping another browser window)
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

$sec = Get-Content -Raw -Encoding UTF8 $SecretsPath | ConvertFrom-Json
$token = [string]$sec.bridge_token
if ([string]::IsNullOrWhiteSpace($token)) {
    throw "Missing bridge_token in $SecretsPath"
}

# Process-only isolation: clear inherited proxy vars & force NO_PROXY for loopback so 127.0.0.1:18765
# never accidentally routes through a system/local HTTP proxy.
$env:HTTP_PROXY = ""
$env:HTTPS_PROXY = ""
$env:ALL_PROXY = ""
$env:http_proxy = ""
$env:https_proxy = ""
$env:all_proxy = ""
$env:NO_PROXY = "127.0.0.1,localhost"
$env:no_proxy = "127.0.0.1,localhost"

# Session-only Gemini API credentials for agy ChainedAuth (silent gemini_api_key auth)
$env:GEMINI_API_KEY = $token
$env:GOOGLE_GEMINI_BASE_URL = $baseUrl

# Avoid duplicating --model if caller already supplied one, and disable agy built-in slash expansion
# in print mode so /model, /new, /usage, /handoff, /web reach the local bridge directly.
$hasModelFlag = $false
$isPrintMode = $false
$hasDisableSlash = $false
foreach ($a in $args) {
    if ($a -eq "--model" -or $a -like "--model=*") { $hasModelFlag = $true }
    if ($a -eq "-p" -or $a -eq "--print" -or $a -eq "--prompt") { $isPrintMode = $true }
    if ($a -eq "--disable-slash-commands") { $hasDisableSlash = $true }
}

$cliArgs = @("--settings", $SessionSettings)
if (-not $hasModelFlag) {
    $cliArgs += @("--model", "gemini-4-hydrogen-low")
}
if ($isPrintMode -and -not $hasDisableSlash) {
    $cliArgs += "--disable-slash-commands"
}
if ($args.Count -gt 0) {
    $cliArgs += $args
}

& $AgyExe @cliArgs
exit $LASTEXITCODE
