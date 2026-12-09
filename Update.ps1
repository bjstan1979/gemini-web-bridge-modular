# One-click safe upgrader for Gemini Web Bridge CLI (Windows).
# Stops running bridge/dedicated browser safely, pulls latest main via fast-forward only,
# updates venv dependencies only when requirements.txt changed (or -ForcePip),
# and preserves 100% of profiles/, config.json, secrets.json, goals/, and handoffs/.

param(
    [string]$Branch = "main",
    [switch]$ForcePip,
    [switch]$SkipStop
)

$ErrorActionPreference = "Stop"
$Root = $PSScriptRoot
$VenvPython = Join-Path $Root "venv\Scripts\python.exe"
$StopScript = Join-Path $Root "scripts\Stop-All.ps1"
$CacheFile = Join-Path $Root "logs\update_check.json"

Write-Host "[Update] Project root: $Root" -ForegroundColor Cyan

if (-not (Test-Path (Join-Path $Root ".git"))) {
    Write-Host "[Update] Error: This directory is not a Git repository." -ForegroundColor Red
    Write-Host "[Update] Download the latest release from https://github.com/Krittof/gemini-web-bridge-cli/releases/latest" -ForegroundColor Yellow
    Write-Host "[Update] Keep profiles/, config.json, and secrets.json intact when replacing code." -ForegroundColor Yellow
    exit 1
}

Push-Location $Root
try {
    $dirty = git status --porcelain --untracked-files=no
    if ($dirty) {
        Write-Host "[Update] Aborted: local tracked files have uncommitted changes:" -ForegroundColor Yellow
        $dirty | ForEach-Object { Write-Host "  $_" -ForegroundColor DarkYellow }
        Write-Host "[Update] Run 'git stash' first, then re-run Update.ps1." -ForegroundColor Yellow
        exit 1
    }

    if (-not $SkipStop -and (Test-Path $StopScript)) {
        Write-Host "[Update] Stopping running bridge & dedicated browser safely..." -ForegroundColor Cyan
        & powershell -NoProfile -ExecutionPolicy Bypass -File $StopScript | Out-Null
    }

    $oldHead = (git rev-parse HEAD).Trim()
    Write-Host "[Update] Fetching origin/$Branch..." -ForegroundColor Cyan
    git fetch origin $Branch
    if ($LASTEXITCODE -ne 0) { throw "git fetch origin $Branch failed." }

    Write-Host "[Update] Fast-forwarding branch '$Branch'..." -ForegroundColor Cyan
    git pull --ff-only origin $Branch
    if ($LASTEXITCODE -ne 0) {
        throw "git pull --ff-only failed. Your local branch may have diverged from origin/$Branch."
    }

    $newHead = (git rev-parse HEAD).Trim()
    if (Test-Path $CacheFile) {
        Remove-Item -Force $CacheFile -ErrorAction SilentlyContinue
    }

    if ($oldHead -eq $newHead) {
        Write-Host "[Update] Already up to date ($($oldHead.Substring(0, 8)))." -ForegroundColor Green
        if (-not $ForcePip) {
            exit 0
        }
    }

    $changedFiles = @()
    if ($oldHead -ne $newHead) {
        $changedFiles = @(git diff --name-only $oldHead $newHead)
        Write-Host "[Update] Updated $($oldHead.Substring(0, 8)) -> $($newHead.Substring(0, 8)) ($($changedFiles.Count) files)." -ForegroundColor Green
    }

    $reqChanged = $ForcePip -or ($changedFiles | Where-Object { $_ -eq "requirements.txt" })
    if ($reqChanged) {
        if (Test-Path $VenvPython) {
            Write-Host "[Update] Syncing Python dependencies from requirements.txt..." -ForegroundColor Cyan
            & $VenvPython -m pip install -r (Join-Path $Root "requirements.txt")
            if ($LASTEXITCODE -ne 0) { throw "pip install -r requirements.txt failed." }
        } else {
            Write-Host "[Update] Warning: venv not found. Run Install.ps1 to initialize venv." -ForegroundColor Yellow
        }
    }

    $extChanged = $changedFiles | Where-Object { $_ -like "extension/*" }
    Write-Host "[Update] Preserved profiles/, config.json, secrets.json, goals/, and handoffs/." -ForegroundColor Green
    if ($extChanged) {
        Write-Host ""
        Write-Host "[Update] NOTE: extension/ files were updated!" -ForegroundColor Yellow
        Write-Host "  After starting CLI, type '/reload' to hot-reload the extension (or click Reload in edge://extensions)." -ForegroundColor Yellow
    }
    Write-Host "[Update] Done! Launch Gemini Web Bridge CLI via 一键启动-Gemini网页CLI.cmd or your Desktop shortcut." -ForegroundColor Green
} finally {
    Pop-Location
}
