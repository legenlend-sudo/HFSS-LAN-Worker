# Set-WorkerConfig.ps1 - safely update worker settings (concurrency, disk guard, TTL, ports, AEDT)
# without regenerating token/CA. Stops the worker, updates config\deployment.json, runs 01-Configure.ps1,
# and restarts if it was running.
#
# Examples:
#   .\Set-WorkerConfig.ps1 -MaxConcurrentJobs 2 -MinFreeGb 30
#   .\Set-WorkerConfig.ps1 -WarnFreeGb 80 -EmergencyFreeGb 10 -UnackedTtlHours 24
#   .\Set-WorkerConfig.ps1 -Show
param(
    [int]$MaxConcurrentJobs = -1,
    [double]$MinFreeGb = -1,
    [double]$WarnFreeGb = -1,
    [double]$EmergencyFreeGb = -1,
    [double]$UnackedTtlHours = -1,
    [int]$MaxRecords = -1,
    [string]$AedtTempDir = $null,
    [string]$AedtVersion = '',
    [string]$AedtRoot = '',
    [string]$BridgeIp = '',
    [switch]$Show,
    [switch]$NoRestart
)

$ErrorActionPreference = 'Stop'
$root = (Resolve-Path -LiteralPath $PSScriptRoot).Path
$configPath = Join-Path $root 'config\deployment.json'
if (-not (Test-Path -LiteralPath $configPath)) {
    throw 'config\deployment.json not found. Run Install-Worker.ps1 or 00-Setup.ps1 first.'
}

$cfg = Get-Content -LiteralPath $configPath -Raw -Encoding UTF8 | ConvertFrom-Json
if ($Show) {
    $cfg | ConvertTo-Json -Depth 4
    return
}

function Set-Prop($obj, [string]$name, $value) {
    if ($null -eq $obj.PSObject.Properties[$name]) {
        $obj | Add-Member -MemberType NoteProperty -Name $name -Value $value
    } else {
        $obj.$name = $value
    }
}

$changed = $false
if ($MaxConcurrentJobs -ge 1) { Set-Prop $cfg 'max_concurrent_jobs' $MaxConcurrentJobs; $changed = $true }
elseif ($MaxConcurrentJobs -ne -1) { throw 'MaxConcurrentJobs must be >= 1.' }
if ($MinFreeGb -ge 0) { Set-Prop $cfg 'min_free_gb' $MinFreeGb; $changed = $true }
if ($WarnFreeGb -ge 0) { Set-Prop $cfg 'warn_free_gb' $WarnFreeGb; $changed = $true }
if ($EmergencyFreeGb -ge 0) { Set-Prop $cfg 'emergency_free_gb' $EmergencyFreeGb; $changed = $true }
if ($UnackedTtlHours -ge 0) { Set-Prop $cfg 'unacked_ttl_hours' $UnackedTtlHours; $changed = $true }
if ($MaxRecords -ge 0) { Set-Prop $cfg 'max_records' $MaxRecords; $changed = $true }
if ($PSBoundParameters.ContainsKey('AedtTempDir')) { Set-Prop $cfg 'aedt_temp_dir' $AedtTempDir; $changed = $true }
if ($AedtVersion) { Set-Prop $cfg 'aedt_version' $AedtVersion; $changed = $true }
if ($AedtRoot) { Set-Prop $cfg 'aedt_root' $AedtRoot; $changed = $true }
if ($BridgeIp) { Set-Prop $cfg 'bridge_ip' $BridgeIp; $changed = $true }

if (-not $changed) {
    Write-Host 'No settings changed. Current config\deployment.json:'
    $cfg | ConvertTo-Json -Depth 4
    return
}

$python = Join-Path $root 'runtime\python\python.exe'
$wasRunning = $false
try {
    $stRaw = & $python -B -m hfss_direct_worker.deployment status 2>$null
    if ($LASTEXITCODE -eq 0 -and $stRaw) {
        $wasRunning = [bool](($stRaw -join "`n") | ConvertFrom-Json).running
    }
} catch { }

if ($wasRunning) {
    Write-Host 'Stopping worker to apply configuration...'
    & (Join-Path $root '06-Stop.ps1')
}

$json = $cfg | ConvertTo-Json -Depth 4
[IO.File]::WriteAllText($configPath, $json + "`r`n", (New-Object Text.UTF8Encoding($false)))
Write-Host 'Updated config\deployment.json:'
Write-Host $json

& (Join-Path $root '01-Configure.ps1')

if ($BridgeIp) {
    Write-Host 'NOTE: bridge_ip changed; re-run 02-Enable-Firewall.ps1 as Administrator to update the firewall allowlist.' -ForegroundColor Yellow
}

if ($wasRunning -and -not $NoRestart) {
    Write-Host 'Restarting worker...'
    & (Join-Path $root '03-Start.ps1')
    & (Join-Path $root '09-Status.ps1')
}
