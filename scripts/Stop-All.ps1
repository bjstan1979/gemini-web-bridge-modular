# Gracefully stop the local bridge daemon AND close only the dedicated Gemini Bridge browser windows
# (strictly filters by <project-root>\profiles\; never touches your normal Chrome/Edge).

$ErrorActionPreference = "SilentlyContinue"
$Root = Split-Path -Parent $PSScriptRoot
$ConfigPath = Join-Path $Root "config.json"
$profilesRoot = Join-Path $Root "profiles"
if (Test-Path $ConfigPath) {
    try {
        $cfg = Get-Content -Raw -Encoding UTF8 $ConfigPath | ConvertFrom-Json
        if ($cfg.profiles -and $cfg.profiles.root_dir) {
            $configuredRoot = [string]$cfg.profiles.root_dir
            if ([System.IO.Path]::IsPathRooted($configuredRoot)) {
                $profilesRoot = $configuredRoot
            } else {
                $profilesRoot = Join-Path $Root $configuredRoot
            }
        }
    } catch {}
}
$ProfilesPrefix = [System.IO.Path]::GetFullPath($profilesRoot).TrimEnd('\') + '\'

& (Join-Path $Root "scripts\Stop-Bridge.ps1")

$closed = @()
Get-CimInstance Win32_Process -Filter "Name='msedge.exe' OR Name='chrome.exe'" | Where-Object {
    $_.CommandLine -and $_.CommandLine.IndexOf($ProfilesPrefix, [System.StringComparison]::OrdinalIgnoreCase) -ge 0 -and $_.CommandLine -notlike "*--type=*"
} | ForEach-Object {
    $p = Get-Process -Id $_.ProcessId -ErrorAction SilentlyContinue
    if ($p) {
        $p.CloseMainWindow() | Out-Null
        $closed += $_.ProcessId
    }
}

if ($closed.Count -gt 0) {
    Start-Sleep -Milliseconds 1200
    foreach ($pidVal in $closed) {
        $still = Get-Process -Id $pidVal -ErrorAction SilentlyContinue
        if ($still) { Stop-Process -Id $pidVal -Force -ErrorAction SilentlyContinue }
    }
    Write-Host "[Stop-All] Closed dedicated Gemini browser window(s): $($closed -join ', ')" -ForegroundColor Yellow
} else {
    Write-Host "[Stop-All] No dedicated Gemini browser windows running." -ForegroundColor Gray
}
