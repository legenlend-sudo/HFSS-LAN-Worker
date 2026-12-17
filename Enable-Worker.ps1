# Enable-Worker.ps1 - re-enable the autostart/watchdog task and start the worker.
$ErrorActionPreference = 'Stop'
$root = (Resolve-Path -LiteralPath $PSScriptRoot).Path
$configPath = Join-Path $root 'config\deployment.json'
if (-not (Test-Path -LiteralPath $configPath)) {
    throw 'No config\deployment.json found. Run Install-Worker.ps1 first.'
}
$cfg = Get-Content -LiteralPath $configPath -Raw -Encoding UTF8 | ConvertFrom-Json
$taskName = "HFSS-LAN-Worker-$($cfg.worker_id)"
$task = Get-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue
if ($task) {
    Enable-ScheduledTask -TaskName $taskName | Out-Null
    Write-Host "Re-enabled autostart/watchdog task: $taskName"
} else {
    & (Join-Path $root '07-Install-Logon-Task.ps1')
}
& (Join-Path $root '03-Start.ps1')
& (Join-Path $root '09-Status.ps1')
