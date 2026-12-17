$ErrorActionPreference = 'Stop'
$config = Get-Content -LiteralPath (Join-Path $PSScriptRoot 'config\deployment.json') -Encoding UTF8 -Raw | ConvertFrom-Json
if ($config.worker_id -notmatch '^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$') { throw 'Invalid worker_id' }
$taskName = "HFSS-LAN-Worker-$($config.worker_id)"
if (Get-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue) {
    Unregister-ScheduledTask -TaskName $taskName -Confirm:$false
}
Write-Host "Removed logon task: $taskName"
