param(
    [ValidateSet("chrome", "edge", "auto")]
    [string]$Browser = "chrome"
)

$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
$ConfigPath = Join-Path $Root "config.json"
$ExampleConfigPath = Join-Path $Root "config.example.json"
if (-not (Test-Path $ConfigPath) -and (Test-Path $ExampleConfigPath)) {
    Copy-Item -Path $ExampleConfigPath -Destination $ConfigPath
}

$cfg = Get-Content -Raw -Encoding UTF8 $ConfigPath | ConvertFrom-Json
$bridgeHost = if ($cfg.host) { [string]$cfg.host } else { "127.0.0.1" }
$bridgePort = if ($cfg.port) { [int]$cfg.port } else { 18765 }
$baseUrl = "http://${bridgeHost}:${bridgePort}"

# Ensure bridge is running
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

$chromePaths = @(
    "C:\Program Files\Google\Chrome\Application\chrome.exe",
    "C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    (Join-Path $env:LOCALAPPDATA "Google\Chrome\Application\chrome.exe")
)
$edgePaths = @(
    "C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    "C:\Program Files\Microsoft\Edge\Application\msedge.exe"
)
$order = if ($Browser -eq "edge") { $edgePaths + $chromePaths } else { $chromePaths + $edgePaths }
$exe = $null
foreach ($p in $order) {
    if ($p -and (Test-Path $p)) { $exe = $p; break }
}

if (-not $exe) {
    Start-Process $baseUrl | Out-Null
    exit 0
}

$profilesRoot = if ($cfg.profiles -and $cfg.profiles.root_dir) {
    $configured = [string]$cfg.profiles.root_dir
    if ([System.IO.Path]::IsPathRooted($configured)) { $configured } else { Join-Path $Root $configured }
} else {
    Join-Path $Root "profiles"
}
$companionProfile = Join-Path $profilesRoot "_companion"
if (-not (Test-Path $companionProfile)) {
    New-Item -ItemType Directory -Force -Path $companionProfile | Out-Null
}

function Quote-Arg {
    param([string]$a)
    $s = [regex]::Replace($a, '(\*)"', '$1$1\"')
    $s = [regex]::Replace($s, '(\+)$', '$1$1')
    return '"' + $s + '"'
}
$companionArgs = @(
    "--user-data-dir=$companionProfile",
    "--app=$baseUrl",
    "--window-size=460,760",
    "--no-first-run",
    "--no-default-browser-check"
)
$quotedCompanionArgs = @()
foreach ($a in $companionArgs) { $quotedCompanionArgs += Quote-Arg $a }
Start-Process -FilePath $exe -ArgumentList $quotedCompanionArgs -WindowStyle Normal | Out-Null
Write-Host "[Companion] Opened mini-window for $baseUrl" -ForegroundColor Green
