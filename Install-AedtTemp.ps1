# Install-AedtTemp.ps1 - optional: keep AEDT temporary files inside this bundle.
# AEDT normally uses a machine-wide temp directory configured in
#   <AEDT install>\config\default.cfg
# This script points it to <bundle>\state\aedt_temp so per-task scratch does not
# accumulate elsewhere. Requires an Administrator PowerShell. Run once per host.
#
#   powershell -NoProfile -ExecutionPolicy Bypass -File .\Install-AedtTemp.ps1
#   powershell -NoProfile -ExecutionPolicy Bypass -File .\Install-AedtTemp.ps1 -Remove
param(
    [switch]$Remove
)

$ErrorActionPreference = 'Stop'
$root = $PSScriptRoot
$identity = [Security.Principal.WindowsIdentity]::GetCurrent()
$principal = New-Object Security.Principal.WindowsPrincipal($identity)
if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    throw 'Run this script from an Administrator PowerShell window.'
}

$configPath = Join-Path $root 'config\deployment.json'
if (-not (Test-Path $configPath)) { throw 'Run 00-Setup.ps1 first.' }
$config = Get-Content -LiteralPath $configPath -Raw -Encoding UTF8 | ConvertFrom-Json
$defaultCfg = Join-Path $config.aedt_root 'config\default.cfg'
if (-not (Test-Path $defaultCfg)) { throw "AEDT default.cfg not found: $defaultCfg" }

$backup = Join-Path $root 'state\aedt-default.cfg.bak'
$tempDir = Join-Path $root 'state\aedt_temp'
New-Item -ItemType Directory -Force -Path $tempDir | Out-Null

if ($Remove) {
    if (Test-Path $backup) {
        Copy-Item -LiteralPath $backup -Destination $defaultCfg -Force
        Write-Host "Restored $defaultCfg from $backup"
    } else {
        Write-Host 'No backup found; nothing to restore.'
    }
    return
}

if (-not (Test-Path $backup)) { Copy-Item -LiteralPath $defaultCfg -Destination $backup -Force }

# AEDT config uses forward slashes.
$forward = $tempDir.Replace('\', '/')
$body = @"
`$begin 'Config'
`ttempdirectory='$forward'
`$end 'Config'
"@
$body = $body -replace "`r?`n", "`r`n"
[System.IO.File]::WriteAllText($defaultCfg, $body, [System.Text.Encoding]::ASCII)
Write-Host "AEDT temp directory set to: $tempDir"
Write-Host "Original file backed up to: $backup"
Write-Host 'Restart any running AEDT process for the change to take effect.'
