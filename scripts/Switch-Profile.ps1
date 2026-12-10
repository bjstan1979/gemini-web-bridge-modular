param(
    [Parameter(Mandatory = $true)]
    [string]$Profile,
    [string]$Label = "",
    [string]$McpAppName = "",
    [string]$ChipQuery = "",
    [ValidateSet("auto", "edge", "chrome")]
    [string]$Browser = "auto",
    [switch]$SkipConfigWrite
)

$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
$ConfigPath = Join-Path $Root "config.json"

if ($Profile -notmatch '^[a-zA-Z0-9_-]{1,32}$') {
    throw "Invalid profile id '$Profile'. Use 1-32 characters of letters, digits, '-' or '_'."
}

if (-not $SkipConfigWrite) {
    $cfg = Get-Content -Raw -Encoding UTF8 $ConfigPath | ConvertFrom-Json
    if (-not $cfg.profiles) {
        $cfg | Add-Member -NotePropertyName profiles -NotePropertyValue ([PSCustomObject]@{
            root_dir = (Join-Path $Root "profiles")
            active = $Profile
            items = [PSCustomObject]@{}
        })
    }
    $existingProps = $cfg.profiles.items.PSObject.Properties.Name
    if ($existingProps -notcontains $Profile) {
        $appName = if ($McpAppName) { $McpAppName } elseif ($cfg.mcp_prefix.app_name) { [string]$cfg.mcp_prefix.app_name } else { "Local Shell Mcp" }
        $chip = if ($ChipQuery) { $ChipQuery } elseif ($cfg.mcp_prefix.chip_query) { [string]$cfg.mcp_prefix.chip_query } else { "Local" }
        $disp = if ($Label) { $Label } else { $Profile }
        $cfg.profiles.items | Add-Member -NotePropertyName $Profile -NotePropertyValue ([PSCustomObject]@{
            label = $disp
            mcp_app_name = $appName
            chip_query = $chip
        })
    }
    $cfg.profiles.active = $Profile
    $jsonOut = $cfg | ConvertTo-Json -Depth 10
    [System.IO.File]::WriteAllText($ConfigPath, $jsonOut + "`n", (New-Object System.Text.UTF8Encoding($false)))
    Write-Host "[Profile] Active profile set to '$Profile'" -ForegroundColor Green
}

# -SwitchAccounts: close any other account's browser first, so the two are never logged in at once.
& (Join-Path $Root "scripts\Start-Engine.ps1") -Profile $Profile -Browser $Browser -SwitchAccounts
