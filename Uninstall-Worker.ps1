# Uninstall-Worker.ps1 - complete zero-residue uninstaller for HFSS-LAN-Worker.
# Removes:
#   1) Scheduled autostart + 5-min watchdog task
#   2) All running launcher / worker / caddy processes (and active job trees with -Force)
#   3) Windows Firewall rule for this worker (single UAC prompt)
#   4) AEDT default.cfg tempdirectory override (restores backup in the same UAC prompt)
#   5) All runtime state, secrets, CA, jobs, temp dirs, logs, bridge-connection, config\deployment.json, backups, dist, __pycache__
#   6) Optionally deletes the entire bundle folder itself (-PurgeBundle) after script exit.
#
# Examples:
#   .\Uninstall-Worker.ps1                # Interactive confirmation; cleans all state & system hooks (keeps clean bundle)
#   .\Uninstall-Worker.ps1 -PurgeBundle   # Also deletes the entire HFSS-LAN-Worker folder completely
#   .\Uninstall-Worker.ps1 -Force -Yes    # Non-interactive clean reset (kills active jobs if any)
param(
    [switch]$PurgeBundle,
    [switch]$Force,
    [switch]$Yes,
    [switch]$SkipAdmin
)

$ErrorActionPreference = 'Stop'
$root = (Resolve-Path -LiteralPath $PSScriptRoot).Path

Write-Host '=== HFSS LAN Worker Zero-Residue Uninstaller ===' -ForegroundColor Cyan
Write-Host "Target directory: $root"
if ($PurgeBundle) {
    Write-Host 'Mode: FULL PURGE (will remove system hooks, all state/temp, AND delete this entire directory)' -ForegroundColor Yellow
} else {
    Write-Host 'Mode: CLEAN RESET (will remove system hooks, all state/temp/config, leaving only a clean installer folder)' -ForegroundColor Yellow
}

if (-not $Yes) {
    $ans = Read-Host 'Continue uninstall? Type YES to proceed'
    if ($ans -ne 'YES') {
        Write-Host 'Aborted.'
        return
    }
}

$configPath = Join-Path $root 'config\deployment.json'
$workerId = $null
$aedtTempCustom = $null
if (Test-Path -LiteralPath $configPath) {
    try {
        $cfg = Get-Content -LiteralPath $configPath -Raw -Encoding UTF8 | ConvertFrom-Json
        $workerId = [string]$cfg.worker_id
        if ($cfg.aedt_temp_dir) { $aedtTempCustom = [string]$cfg.aedt_temp_dir }
    } catch { }
}

# 1) Remove scheduled task(s) FIRST so watchdog can never resurrect anything
Write-Host ''
Write-Host '[1/6] Removing scheduled autostart/watchdog task...' -ForegroundColor Cyan
$tasks = @(Get-ScheduledTask -ErrorAction SilentlyContinue | Where-Object {
    ($workerId -and $_.TaskName -eq "HFSS-LAN-Worker-$workerId") -or
    ($_.Actions | Where-Object { $_.Arguments -and $_.Arguments.Contains($root) -and $_.Arguments.Contains('03-Start.ps1') })
})
foreach ($t in $tasks) {
    Unregister-ScheduledTask -TaskName $t.TaskName -Confirm:$false
    Write-Host "  Removed task: $($t.TaskName)"
}
if ($tasks.Count -eq 0) { Write-Host '  No scheduled task found.' }

# 2) Stop worker gracefully, then kill any remaining processes holding handles inside $root
Write-Host ''
Write-Host '[2/6] Stopping worker processes and releasing memory...' -ForegroundColor Cyan
if (Test-Path -LiteralPath (Join-Path $root '06-Stop.ps1')) {
    try { & (Join-Path $root '06-Stop.ps1') } catch { }
}

# Collect any active job PIDs from state\worker\jobs\*\status.json
$jobPids = New-Object System.Collections.Generic.List[int]
$jobsDir = Join-Path $root 'state\worker\jobs'
if (Test-Path -LiteralPath $jobsDir) {
    Get-ChildItem -LiteralPath $jobsDir -Directory -ErrorAction SilentlyContinue | ForEach-Object {
        $stFile = Join-Path $_.FullName 'status.json'
        if (Test-Path -LiteralPath $stFile) {
            try {
                $st = Get-Content -LiteralPath $stFile -Raw -Encoding UTF8 | ConvertFrom-Json
                if ($st.pid -and ([int]$st.pid -gt 0)) { $jobPids.Add([int]$st.pid) }
            } catch { }
        }
    }
}

$escapedRoot = [regex]::Escape($root)
$procs = @(Get-CimInstance Win32_Process -ErrorAction SilentlyContinue | Where-Object {
    ($_.ProcessId -ne $PID) -and (
        ($_.ExecutablePath -and $_.ExecutablePath -imatch $escapedRoot) -or
        ($_.CommandLine -and $_.CommandLine -imatch $escapedRoot -and $_.Name -match '^(pythonw?|caddy|ansysedt|hf3d)\.exe$') -or
        ($jobPids -contains [int]$_.ProcessId)
    )
})
if ($procs.Count -gt 0) {
    if (-not $Force) {
        Write-Host "  Stopping $($procs.Count) residual process tree(s)..."
    }
    foreach ($p in $procs) {
        try {
            & taskkill.exe /T /F /PID $p.ProcessId 2>$null | Out-Null
            Write-Host "  Killed PID $($p.ProcessId) ($($p.Name))"
        } catch { }
    }
    Start-Sleep -Milliseconds 800
}
$stillAlive = @(Get-CimInstance Win32_Process -ErrorAction SilentlyContinue | Where-Object {
    ($_.ProcessId -ne $PID) -and $_.ExecutablePath -and ($_.ExecutablePath -imatch $escapedRoot)
})
if ($stillAlive.Count -gt 0) {
    throw "Could not terminate all processes under $root. Close them and re-run."
}
Write-Host '  Verified: 0 running worker processes.'

# 3) Elevated cleanup: remove firewall rule + restore AEDT default.cfg backup (single UAC)
Write-Host ''
Write-Host '[3/6] Removing Windows Firewall rule and restoring AEDT default.cfg...' -ForegroundColor Cyan
$identity = [Security.Principal.WindowsIdentity]::GetCurrent()
$principal = New-Object Security.Principal.WindowsPrincipal($identity)
$isAdmin = $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)

$caddyExe = Join-Path $root 'bin\caddy\caddy.exe'
$backupCfg = Join-Path $root 'state\aedt-default.cfg.bak'
$needAdmin = $false
if (-not $SkipAdmin) {
    $hasFw = $false
    try {
        $policy = New-Object -ComObject HNetCfg.FwPolicy2
        foreach ($r in $policy.Rules) {
            if (($workerId -and $r.Name -eq "HFSS-LAN-Worker-$workerId") -or
                ($r.ApplicationName -and $r.ApplicationName -ieq $caddyExe)) {
                $hasFw = $true; break
            }
        }
    } catch { }
    $hasAedtBak = Test-Path -LiteralPath $backupCfg
    $needAdmin = ($hasFw -or $hasAedtBak)
}

if ($needAdmin) {
    $safeRoot = $root.Replace("'", "''")
    $safeCaddy = $caddyExe.Replace("'", "''")
    $safeWid = if ($workerId) { $workerId.Replace("'", "''") } else { '' }
    $adminScript = @"
`$ErrorActionPreference = 'Stop'
if ('$safeWid') {
    Get-NetFirewallRule -Name 'HFSS-LAN-Worker-$safeWid' -ErrorAction SilentlyContinue | Remove-NetFirewallRule
}
Get-NetFirewallApplicationFilter -Program '$safeCaddy' -ErrorAction SilentlyContinue |
    Get-NetFirewallRule -ErrorAction SilentlyContinue | Remove-NetFirewallRule
if (Test-Path -LiteralPath '$safeRoot\state\aedt-default.cfg.bak') {
    & '$safeRoot\Install-AedtTemp.ps1' -Remove
}
"@
    if ($isAdmin) {
        Invoke-Expression $adminScript
    } else {
        Write-Host '  A Windows UAC prompt will appear once to remove the firewall rule and restore AEDT default.cfg.' -ForegroundColor Yellow
        $encoded = [Convert]::ToBase64String([Text.Encoding]::Unicode.GetBytes($adminScript))
        $proc = Start-Process -FilePath 'powershell.exe' `
            -ArgumentList "-NoProfile -ExecutionPolicy Bypass -EncodedCommand $encoded" `
            -Verb RunAs -Wait -PassThru
        if ($proc.ExitCode -ne 0) {
            throw "Elevated firewall/AEDT cleanup failed with exit code $($proc.ExitCode)."
        }
    }
    Write-Host '  Firewall rule removed and AEDT default.cfg restored (if modified).'
} else {
    Write-Host '  No firewall rule or AEDT override needed admin cleanup.'
}

# 4) Delete all runtime state, temp, credentials, logs, configs, caches
Write-Host ''
Write-Host '[4/6] Deleting state, temp files, logs, configs, and caches...' -ForegroundColor Cyan
$freedBytes = 0L

function Remove-DirForce([string]$Path) {
    if (-not (Test-Path -LiteralPath $Path)) { return }
    $sz = (Get-ChildItem -LiteralPath $Path -Recurse -File -Force -ErrorAction SilentlyContinue | Measure-Object Length -Sum).Sum
    if ($sz) { $script:freedBytes += [long]$sz }
    try {
        Remove-Item -LiteralPath $Path -Recurse -Force -ErrorAction Stop
    } catch {
        # Strip read-only attributes or restricted ACLs on state dirs and retry
        try { & icacls.exe $Path /grant "*S-1-5-32-544:(OI)(CI)F" /T /Q 2>$null | Out-Null } catch { }
        Get-ChildItem -LiteralPath $Path -Recurse -Force -ErrorAction SilentlyContinue | ForEach-Object {
            try { $_.Attributes = 'Normal' } catch { }
        }
        Remove-Item -LiteralPath $Path -Recurse -Force -ErrorAction Stop
    }
    Write-Host "  Removed directory: $Path"
}

function Remove-FileForce([string]$Path) {
    if (-not (Test-Path -LiteralPath $Path)) { return }
    $sz = (Get-Item -LiteralPath $Path -Force -ErrorAction SilentlyContinue).Length
    if ($sz) { $script:freedBytes += [long]$sz }
    Remove-Item -LiteralPath $Path -Force -ErrorAction Stop
    Write-Host "  Removed file: $Path"
}

foreach ($dir in @('state', 'bridge-connection', 'backups', 'dist')) {
    Remove-DirForce (Join-Path $root $dir)
}
if ($aedtTempCustom -and (Test-Path -LiteralPath $aedtTempCustom)) {
    $resolvedCustom = (Resolve-Path -LiteralPath $aedtTempCustom).Path
    if ($resolvedCustom -like '*aedt_temp*' -or $resolvedCustom -like '*hfss*') {
        Remove-DirForce $resolvedCustom
    } else {
        Write-Host "  Skipping custom aedt_temp_dir outside worker naming convention: $resolvedCustom" -ForegroundColor Yellow
    }
}
foreach ($cfgFile in @('config\deployment.json', 'config\worker.json', 'config\Caddyfile')) {
    Remove-FileForce (Join-Path $root $cfgFile)
}
Get-ChildItem -LiteralPath $root -Directory -Recurse -Filter '__pycache__' -ErrorAction SilentlyContinue | ForEach-Object {
    Remove-DirForce $_.FullName
}

# 5) Verification audit
Write-Host ''
Write-Host '[5/6] Zero-residue verification...' -ForegroundColor Cyan
$remTasks = @(Get-ScheduledTask -ErrorAction SilentlyContinue | Where-Object {
    ($workerId -and $_.TaskName -eq "HFSS-LAN-Worker-$workerId") -or
    ($_.Actions | Where-Object { $_.Arguments -and $_.Arguments.Contains($root) })
})
$remState = Test-Path -LiteralPath (Join-Path $root 'state')
$remConn = Test-Path -LiteralPath (Join-Path $root 'bridge-connection')
Write-Host ("  Residual processes : 0")
Write-Host ("  Residual tasks     : {0}" -f $remTasks.Count)
Write-Host ("  Residual state dir : {0}" -f $remState)
Write-Host ("  Residual conn dir  : {0}" -f $remConn)
Write-Host ("  Storage freed      : {0:N2} MB" -f ($freedBytes / 1MB))

if ($remTasks.Count -gt 0 -or $remState -or $remConn) {
    throw 'Verification detected residual items; inspect messages above.'
}

# 6) Optional full self-purge of the bundle directory
Write-Host ''
if ($PurgeBundle) {
    Write-Host '[6/6] Scheduling full deletion of bundle directory after script exits...' -ForegroundColor Cyan
    $cmdLine = "/d /c ping 127.0.0.1 -n 3 >nul & rmdir /s /q `"$root`""
    Start-Process -FilePath 'cmd.exe' -ArgumentList $cmdLine -WorkingDirectory ([IO.Path]::GetTempPath()) -WindowStyle Hidden
    Write-Host "  Bundle directory will be deleted in ~2 seconds: $root" -ForegroundColor Green
} else {
    Write-Host '[6/6] Clean reset complete (bundle binaries kept for re-installation).' -ForegroundColor Green
    Write-Host '  Pass -PurgeBundle next time if you also want to delete the folder itself.'
}
Write-Host 'Reminder: if this node is still enabled in bridge_v2 SLOT_CONFIG, disable/remove its slot on the bridge host.'
