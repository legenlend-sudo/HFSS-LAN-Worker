# Install-Worker.ps1 - one-click offline installer for HFSS-LAN-Worker 1.1.0+
# Runs in the normal HFSS desktop user session and only elevates (UAC) for
# Windows Firewall (02-Enable-Firewall.ps1) and optional AEDT temp redirection
# (Install-AedtTemp.ps1), avoiding wrong-account ACL or scheduled task bugs.
#
# Optional team defaults file: place fleet-defaults.json in this folder or its
# parent folder (e.g., on a USB stick) with keys such as:
#   { "bridge_ip": "100.64.1.10", "max_concurrent_jobs": 1, "min_free_gb": 20 }
param(
    [string]$WorkerId = '',
    [string]$LanIp = '',
    [string]$BridgeIp = '',
    [int]$HttpsPort = 8443,
    [int]$HttpPort = 8791,
    [string]$AedtVersion = '',
    [string]$AedtRoot = '',
    [string]$TaskPython = '',
    [int]$MaxConcurrentJobs = 0,
    [double]$MinFreeGb = -1,
    [double]$WarnFreeGb = -1,
    [double]$EmergencyFreeGb = -1,
    [double]$UnackedTtlHours = -1,
    [int]$MaxRecords = -1,
    [string]$AedtTempDir = '',
    [string]$DefaultsFile = '',
    [switch]$SkipVerify,
    [switch]$SkipAedtTemp,
    [switch]$SkipExport,
    [switch]$AllowAdmin,
    [switch]$NonInteractive,
    [switch]$Force
)

$ErrorActionPreference = 'Stop'
$root = $PSScriptRoot

$identity = [Security.Principal.WindowsIdentity]::GetCurrent()
$principal = New-Object Security.Principal.WindowsPrincipal($identity)
$isAdmin = $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
if ($isAdmin -and -not $AllowAdmin) {
    throw 'Do NOT run Install-Worker.ps1 from an Administrator window. Run it under the normal HFSS desktop user account; it will prompt UAC only for the firewall/AEDT-temp step.'
}

Write-Host '=== HFSS LAN Worker One-Click Installer ===' -ForegroundColor Cyan
Write-Host "Bundle root: $root"
Write-Host "Desktop user: $($identity.Name)"

# 0) Unblock files extracted from an offline zip (avoids Zone.Identifier prompts)
try {
    Get-ChildItem -LiteralPath $root -Recurse -File -ErrorAction SilentlyContinue |
        Unblock-File -ErrorAction SilentlyContinue
} catch { }

# Load optional fleet-defaults.json
if (-not $DefaultsFile) {
    $candidates = @(
        (Join-Path $root 'fleet-defaults.json'),
        (Join-Path (Split-Path -Parent $root) 'fleet-defaults.json')
    )
    foreach ($c in $candidates) {
        if ($c -and (Test-Path -LiteralPath $c)) { $DefaultsFile = $c; break }
    }
}
$defaults = $null
if ($DefaultsFile -and (Test-Path -LiteralPath $DefaultsFile)) {
    Write-Host "Loading team defaults: $DefaultsFile"
    $defaults = Get-Content -LiteralPath $DefaultsFile -Raw -Encoding UTF8 | ConvertFrom-Json
}

if (-not $BridgeIp -and $defaults -and $defaults.bridge_ip) { $BridgeIp = [string]$defaults.bridge_ip }
if ($MaxConcurrentJobs -le 0) {
    $MaxConcurrentJobs = if ($defaults -and $null -ne $defaults.max_concurrent_jobs) { [int]$defaults.max_concurrent_jobs } else { 1 }
}
if ($MinFreeGb -lt 0) {
    $MinFreeGb = if ($defaults -and $null -ne $defaults.min_free_gb) { [double]$defaults.min_free_gb } else { 20 }
}
if ($WarnFreeGb -lt 0) {
    $WarnFreeGb = if ($defaults -and $null -ne $defaults.warn_free_gb) { [double]$defaults.warn_free_gb } else { 50 }
}
if ($EmergencyFreeGb -lt 0) {
    $EmergencyFreeGb = if ($defaults -and $null -ne $defaults.emergency_free_gb) { [double]$defaults.emergency_free_gb } else { 5 }
}
if ($UnackedTtlHours -lt 0) {
    $UnackedTtlHours = if ($defaults -and $null -ne $defaults.unacked_ttl_hours) { [double]$defaults.unacked_ttl_hours } else { 48 }
}
if ($MaxRecords -lt 0) {
    $MaxRecords = if ($defaults -and $null -ne $defaults.max_records) { [int]$defaults.max_records } else { 2000 }
}
if (-not $AedtTempDir -and $defaults -and $defaults.aedt_temp_dir) { $AedtTempDir = [string]$defaults.aedt_temp_dir }

# 1) Verify package integrity
if (-not $SkipVerify) {
    Write-Host ''
    Write-Host '[Step 1/7] Verifying package checksums...' -ForegroundColor Cyan
    & (Join-Path $root 'Verify-Package.ps1')
    if ($LASTEXITCODE -and $LASTEXITCODE -ne 0) { throw 'Verify-Package.ps1 failed.' }
}

# 2) Setup config\deployment.json
$configPath = Join-Path $root 'config\deployment.json'
if (-not (Test-Path -LiteralPath $configPath) -or $Force) {
    Write-Host ''
    Write-Host '[Step 2/7] Detecting network & AEDT and writing config\deployment.json...' -ForegroundColor Cyan
    $setupArgs = @{
        HttpsPort         = $HttpsPort
        HttpPort          = $HttpPort
        MaxConcurrentJobs = $MaxConcurrentJobs
        MinFreeGb         = $MinFreeGb
        WarnFreeGb        = $WarnFreeGb
        EmergencyFreeGb   = $EmergencyFreeGb
        UnackedTtlHours   = $UnackedTtlHours
        MaxRecords        = $MaxRecords
        AedtTempDir       = $AedtTempDir
    }
    if ($WorkerId) { $setupArgs.WorkerId = $WorkerId }
    if ($LanIp) { $setupArgs.LanIp = $LanIp }
    if ($BridgeIp) { $setupArgs.BridgeIp = $BridgeIp }
    if ($AedtVersion) { $setupArgs.AedtVersion = $AedtVersion }
    if ($AedtRoot) { $setupArgs.AedtRoot = $AedtRoot }
    if ($TaskPython) { $setupArgs.TaskPython = $TaskPython }
    if ($NonInteractive) { $setupArgs.NonInteractive = $true }
    if ($Force) { $setupArgs.Force = $true }
    & (Join-Path $root '00-Setup.ps1') @setupArgs
} else {
    Write-Host ''
    Write-Host '[Step 2/7] Keeping existing config\deployment.json (pass -Force to overwrite).' -ForegroundColor Yellow
}

# 3) Configure state ACL, token, worker.json, Caddyfile
Write-Host ''
Write-Host '[Step 3/7] Configuring worker runtime and Caddy HTTPS...' -ForegroundColor Cyan
& (Join-Path $root '01-Configure.ps1')

# 4) Elevated step: Firewall + optional AEDT temp redirect (single UAC prompt)
Write-Host ''
Write-Host '[Step 4/7] Applying Windows Firewall rule (and AEDT temp directory)...' -ForegroundColor Cyan
$elevatedCommands = New-Object System.Collections.Generic.List[string]
$elevatedCommands.Add("& '$($root.Replace("'", "''"))\02-Enable-Firewall.ps1'")
if (-not $SkipAedtTemp) {
    $elevatedCommands.Add("& '$($root.Replace("'", "''"))\Install-AedtTemp.ps1'")
}
$joined = '$ErrorActionPreference = ''Stop''; ' + ($elevatedCommands -join '; ')
if ($isAdmin) {
    Invoke-Expression $joined
} else {
    Write-Host 'A Windows UAC prompt will appear once to configure the firewall and AEDT temp path.' -ForegroundColor Yellow
    $encoded = [Convert]::ToBase64String([Text.Encoding]::Unicode.GetBytes($joined))
    $proc = Start-Process -FilePath 'powershell.exe' `
        -ArgumentList "-NoProfile -ExecutionPolicy Bypass -EncodedCommand $encoded" `
        -Verb RunAs -Wait -PassThru
    if ($proc.ExitCode -ne 0) {
        throw "Elevated firewall/AEDT-temp step failed with exit code $($proc.ExitCode)."
    }
}

# 5) Start worker
Write-Host ''
Write-Host '[Step 5/7] Starting worker service...' -ForegroundColor Cyan
& (Join-Path $root '03-Start.ps1')

# 6) Install logon autostart + 5-min watchdog
Write-Host ''
Write-Host '[Step 6/7] Installing logon autostart + crash watchdog...' -ForegroundColor Cyan
& (Join-Path $root '07-Install-Logon-Task.ps1')

# 7) Full completeness verification & export
Write-Host ''
Write-Host '[Step 7/7] Running completeness gate (04-Test.ps1)...' -ForegroundColor Cyan
& (Join-Path $root '04-Test.ps1')
if ($LASTEXITCODE -and $LASTEXITCODE -ne 0) { throw '04-Test.ps1 failed.' }

if (-not $SkipExport) {
    Write-Host ''
    Write-Host 'Exporting bridge-connection...' -ForegroundColor Cyan
    & (Join-Path $root '05-Export-Connection.ps1')
}

Write-Host ''
Write-Host '=== Installation Complete ===' -ForegroundColor Green
Write-Host 'Copy ONLY the bridge-connection\ directory back to the bridge machine and run register.'
