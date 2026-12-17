# Disable-Worker.ps1 - stop the worker AND disable its logon/watchdog autostart task
# so it stays completely off (0 RAM, 0 background processes, will not restart after 5 min or reboot).
# Also cleans per-job/dead AEDT temp files to free disk space.
# Re-enable anytime with .\Enable-Worker.ps1.
param(
    [switch]$Force,
    [switch]$SkipTempClean
)

$ErrorActionPreference = 'Stop'
$root = (Resolve-Path -LiteralPath $PSScriptRoot).Path
$configPath = Join-Path $root 'config\deployment.json'
$workerId = $null
if (Test-Path -LiteralPath $configPath) {
    try {
        $cfg = Get-Content -LiteralPath $configPath -Raw -Encoding UTF8 | ConvertFrom-Json
        $workerId = [string]$cfg.worker_id
    } catch { }
}

# 1) Disable scheduled task FIRST so the 5-min watchdog cannot race and restart it while stopping
$tasks = @(Get-ScheduledTask -ErrorAction SilentlyContinue | Where-Object {
    ($workerId -and $_.TaskName -eq "HFSS-LAN-Worker-$workerId") -or
    ($_.Actions | Where-Object { $_.Arguments -and $_.Arguments.Contains($root) -and $_.Arguments.Contains('03-Start.ps1') })
})
foreach ($t in $tasks) {
    try {
        Disable-ScheduledTask -TaskName $t.TaskName -ErrorAction Stop | Out-Null
        Write-Host "Disabled autostart/watchdog task: $($t.TaskName)"
    } catch {
        Write-Host "WARN could not disable task $($t.TaskName): $($_.Exception.Message)" -ForegroundColor Yellow
    }
}

# 2) Gracefully stop via 06-Stop.ps1
if (Test-Path -LiteralPath (Join-Path $root '06-Stop.ps1')) {
    try {
        & (Join-Path $root '06-Stop.ps1')
    } catch {
        Write-Host "Graceful stop reported: $($_.Exception.Message)" -ForegroundColor Yellow
    }
}

# 3) Verify no leftover launcher/worker/caddy processes from this bundle remain
function Get-BundleProcesses {
    $escaped = [regex]::Escape($root)
    return @(Get-CimInstance Win32_Process -ErrorAction SilentlyContinue | Where-Object {
        ($_.ProcessId -ne $PID) -and (
            ($_.ExecutablePath -and $_.ExecutablePath -imatch $escaped) -or
            ($_.CommandLine -and $_.CommandLine -imatch $escaped -and $_.Name -match '^(pythonw?|caddy)\.exe$')
        )
    })
}

$leftover = Get-BundleProcesses
if ($leftover.Count -gt 0 -and $Force) {
    foreach ($p in $leftover) {
        try {
            & taskkill.exe /T /F /PID $p.ProcessId 2>$null | Out-Null
            Write-Host "Force-stopped residual process PID $($p.ProcessId) ($($p.Name))"
        } catch { }
    }
    Start-Sleep -Milliseconds 500
    $leftover = Get-BundleProcesses
}

# 4) Clean temp files to release storage immediately
if (-not $SkipTempClean -and (Test-Path -LiteralPath (Join-Path $root 'Clean-WorkerTemp.ps1'))) {
    try {
        & (Join-Path $root 'Clean-WorkerTemp.ps1') -MinAgeMinutes 0
    } catch { }
}

Write-Host ''
if ($leftover.Count -eq 0) {
    Write-Host 'Worker disabled and stopped cleanly: 0 residual processes.' -ForegroundColor Green
} else {
    Write-Host "WARNING: $($leftover.Count) process(es) still running (pass -Force to kill process trees):" -ForegroundColor Yellow
    $leftover | Select-Object ProcessId, Name, CommandLine | Format-Table -AutoSize
}
Write-Host 'Run .\Enable-Worker.ps1 whenever you want to bring this node back online.'
