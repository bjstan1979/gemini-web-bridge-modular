# One-click portable installer for Gemini Web Local Bridge CLI (Windows 10/11).
# Creates local venv, installs dependencies, initializes config.json from config.example.json,
# and optionally creates a Desktop shortcut.

param(
    [switch]$CreateDesktopShortcut
)

$ErrorActionPreference = "Stop"
$Root = $PSScriptRoot
$VenvDir = Join-Path $Root "venv"
$VenvPython = Join-Path $VenvDir "Scripts\python.exe"
$ConfigPath = Join-Path $Root "config.json"
$ExampleConfigPath = Join-Path $Root "config.example.json"

Write-Host "[Install] Project root: $Root" -ForegroundColor Cyan

if (-not (Test-Path $VenvPython)) {
    python -c "import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)"
    if ($LASTEXITCODE -ne 0) {
        throw "Python 3.10+ is required."
    }
    Write-Host "[Install] Creating Python virtual environment..." -ForegroundColor Cyan
    python -m venv $VenvDir
    if ($LASTEXITCODE -ne 0) {
        throw "Failed to create Python virtual environment."
    }
}

Write-Host "[Install] Installing Python dependencies from requirements.txt..." -ForegroundColor Cyan
& $VenvPython -m pip install --upgrade pip | Out-Null
if ($LASTEXITCODE -ne 0) {
    throw "Failed to upgrade pip."
}
& $VenvPython -m pip install -r (Join-Path $Root "requirements.txt")
if ($LASTEXITCODE -ne 0) {
    throw "Failed to install dependencies from requirements.txt."
}

if (-not (Test-Path $ConfigPath) -and (Test-Path $ExampleConfigPath)) {
    Copy-Item -Path $ExampleConfigPath -Destination $ConfigPath
    Write-Host "[Install] Created config.json from config.example.json" -ForegroundColor Green
}

if ($CreateDesktopShortcut) {
    $desktop = [Environment]::GetFolderPath("Desktop")
    $ws = New-Object -ComObject WScript.Shell
    $lnk = $ws.CreateShortcut((Join-Path $desktop "Gemini-Web-CLI.lnk"))
    $lnk.TargetPath = Join-Path $Root "一键启动-Gemini网页CLI.cmd"
    $lnk.WorkingDirectory = $Root
    $lnk.Description = "Launch Gemini Web Bridge CLI"
    $lnk.Save()
    Write-Host "[Install] Created Desktop shortcut: Gemini-Web-CLI.lnk" -ForegroundColor Green
}

Write-Host ""
Write-Host "[Install] Done! Next steps:" -ForegroundColor Green
Write-Host "  1. Run '.\一键启动-Gemini网页CLI.cmd' (or 'powershell -File .\scripts\Launch-All.ps1')."
Write-Host "  2. On first run, type '/browser' in the CLI to show the dedicated Edge/Chrome window,"
Write-Host "     sign into https://gemini.google.com/app, and load the unpacked extension at:"
Write-Host "     $(Join-Path $Root 'extension')"
Write-Host "  3. Type '/browser' again to hide the browser silently in the background."
