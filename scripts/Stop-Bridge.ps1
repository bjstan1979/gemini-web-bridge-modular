$ErrorActionPreference = "SilentlyContinue"
$Root = Split-Path -Parent $PSScriptRoot
$ConfigPath = Join-Path $Root "config.json"
$PidFile = Join-Path $Root "logs\bridge.pid"

$bridgePort = 18765
if (Test-Path $ConfigPath) {
    try {
        $cfg = Get-Content -Raw -Encoding UTF8 $ConfigPath | ConvertFrom-Json
        if ($cfg.port) { $bridgePort = [int]$cfg.port }
    } catch {}
}

$stopped = @()
$RootPrefix = $Root.TrimEnd('\') + '\'

function Test-ProjectBridgeProcess {
    param([int]$TargetPid)
    $cim = Get-CimInstance Win32_Process -Filter "ProcessId=$TargetPid" -ErrorAction SilentlyContinue
    if (-not $cim) { return $false }
    $cmd = if ($cim.CommandLine) { [string]$cim.CommandLine } else { "" }
    $exe = if ($cim.ExecutablePath) { [string]$cim.ExecutablePath } else { "" }
    if ($cmd -notlike "*bridge.server*") { return $false }
    if ($cmd.IndexOf($RootPrefix, [System.StringComparison]::OrdinalIgnoreCase) -lt 0) {
        if ($exe.IndexOf($RootPrefix, [System.StringComparison]::OrdinalIgnoreCase) -lt 0) { return $false }
    }
    return $true
}

if (Test-Path $PidFile) {
    $pidText = (Get-Content -Raw $PidFile).Trim()
    if ($pidText -match '^\d+$') {
        $targetPid = [int]$pidText
        $p = Get-Process -Id $targetPid -ErrorAction SilentlyContinue
        if ($p -and $p.ProcessName -like "python*" -and (Test-ProjectBridgeProcess -TargetPid $targetPid)) {
            Stop-Process -Id $targetPid -Force -ErrorAction SilentlyContinue
            $stopped += $targetPid
        }
    }
    Remove-Item -Force $PidFile -ErrorAction SilentlyContinue
}

# Also check if any python process running bridge.server is still listening on bridgePort
$conns = Get-NetTCPConnection -LocalAddress "127.0.0.1" -LocalPort $bridgePort -State Listen -ErrorAction SilentlyContinue
foreach ($c in $conns) {
    $owPid = $c.OwningProcess
    if ($stopped -contains $owPid) { continue }
    $cim = Get-CimInstance Win32_Process -Filter "ProcessId=$owPid" -ErrorAction SilentlyContinue
    $cmd = if ($cim -and $cim.CommandLine) { [string]$cim.CommandLine } else { "" }
    $exe = if ($cim -and $cim.ExecutablePath) { [string]$cim.ExecutablePath } else { "" }
    if ((($cmd -like "*bridge.server*") -or ($exe.IndexOf($RootPrefix, [System.StringComparison]::OrdinalIgnoreCase) -ge 0)) -and (Test-ProjectBridgeProcess -TargetPid $owPid)) {
        Stop-Process -Id $owPid -Force -ErrorAction SilentlyContinue
        $stopped += $owPid
    }
}

if ($stopped.Count -gt 0) {
    Write-Host "[Bridge] Stopped bridge daemon PID(s): $($stopped -join ', ')" -ForegroundColor Yellow
} else {
    Write-Host "[Bridge] No running bridge daemon found on 127.0.0.1:$bridgePort." -ForegroundColor Gray
}
