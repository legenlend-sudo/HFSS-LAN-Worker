param([int]$WatchdogMinutes = 5)
$ErrorActionPreference = 'Stop'
# Registers a logon trigger plus a repeating watchdog. The logon trigger restores the
# worker after a reboot or logoff; the repetition restarts it within WatchdogMinutes
# when the worker crashes mid-session. 03-Start.ps1 is idempotent, so a repetition
# while the worker is healthy only prints "already_started".
$config = Get-Content -LiteralPath (Join-Path $PSScriptRoot 'config\deployment.json') -Encoding UTF8 -Raw | ConvertFrom-Json
if ($config.worker_id -notmatch '^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$') { throw 'Invalid worker_id' }
if ($WatchdogMinutes -lt 1 -or $WatchdogMinutes -gt 1440) { throw 'WatchdogMinutes must be 1-1440.' }
$taskName = "HFSS-LAN-Worker-$($config.worker_id)"
$account = [Security.Principal.WindowsIdentity]::GetCurrent().Name
$script = Join-Path $PSScriptRoot '03-Start.ps1'
$arguments = '-NoProfile -NonInteractive -ExecutionPolicy Bypass -WindowStyle Hidden -File "{0}"' -f $script
$action = New-ScheduledTaskAction -Execute 'powershell.exe' -Argument $arguments -WorkingDirectory $PSScriptRoot
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $account
$watchdog = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes($WatchdogMinutes) -RepetitionInterval (New-TimeSpan -Minutes $WatchdogMinutes)
$trigger.Repetition = $watchdog.Repetition
$principal = New-ScheduledTaskPrincipal -UserId $account -LogonType Interactive -RunLevel Limited
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -MultipleInstances IgnoreNew
Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $trigger -Principal $principal `
    -Settings $settings -Description 'Start the HFSS LAN worker under its normal HFSS desktop account, and restart it after a crash.' -Force | Out-Null

$registered = Get-ScheduledTask -TaskName $taskName
$repeats = @($registered.Triggers | Where-Object { $_.Repetition -and $_.Repetition.Interval -and $_.Repetition.Interval -ne 'PT0S' })
if ($repeats.Count -eq 0) { throw 'Registered task has no watchdog repetition; the node would not recover from a crash.' }
Write-Host "Installed autostart task: $taskName (account: $account)."
Write-Host "  logon trigger: restores the worker after a reboot or logoff"
Write-Host ("  watchdog: every {0} min (03-Start.ps1 is idempotent; it keeps a healthy worker untouched)" -f $WatchdogMinutes)
