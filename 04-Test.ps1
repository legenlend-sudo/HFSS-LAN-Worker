param([switch]$AllowNoAutostart)
$ErrorActionPreference = 'Stop'
# Deployment completeness gate. The HTTPS smoke test alone does not prove that the
# node is reachable from the bridge or that it comes back after a reboot, so this
# script also checks the listener, the firewall rule and the autostart task.
$root = $PSScriptRoot
$python = Join-Path $root 'runtime\python\python.exe'
$configPath = Join-Path $root 'config\deployment.json'
if (-not (Test-Path -LiteralPath $configPath)) {
    throw 'No config\deployment.json; run 00-Setup.ps1 and 01-Configure.ps1 first.'
}
$config = Get-Content -LiteralPath $configPath -Encoding UTF8 -Raw | ConvertFrom-Json
$httpsPort = [int]$config.https_port
$taskName = "HFSS-LAN-Worker-$($config.worker_id)"
$problems = New-Object System.Collections.Generic.List[string]

function Write-Check([string]$label, [bool]$ok, [string]$detail) {
    $line = '      [{0}] {1}' -f $(if ($ok) { 'OK  ' } else { 'FAIL' }), $label
    if ($detail) { $line += " ($detail)" }
    if ($ok) { Write-Host $line } else { Write-Host $line -ForegroundColor Red }
}

function Get-FirewallRule([string]$name) {
    $policy = New-Object -ComObject HNetCfg.FwPolicy2
    foreach ($rule in $policy.Rules) { if ($rule.Name -eq $name) { return $rule } }
    return $null
}

Write-Host '[1/4] HTTPS self-test (health, smoke task, artifact cleanup)'
$raw = & $python -B -m hfss_direct_worker.deployment test --smoke
if ($LASTEXITCODE -ne 0) { throw 'HTTPS worker self-test failed.' }
$raw | ForEach-Object { Write-Host "      $_" }
$result = ($raw -join "`n") | ConvertFrom-Json
if (-not $result.health -or $result.health.worker_id -ne $config.worker_id) {
    $problems.Add('health did not report this worker_id')
}
if ($result.smoke -ne 'passed') { $problems.Add('smoke task did not report passed') }
if ($result.cleanup -ne 'confirmed') { $problems.Add('artifact cleanup was not confirmed') }
if ($result.health.disk -and $result.health.disk.worker_root) {
    $wr = $result.health.disk.worker_root
    $diskOk = ($wr.level -eq 'ok' -or $wr.level -eq 'warn')
    Write-Check 'disk headroom' $diskOk ("{0} {1} GB free ({2})" -f $wr.drive, $wr.free_gb, $wr.level)
    if (-not $diskOk) { $problems.Add("disk space below min_accept threshold ($($wr.free_gb) GB free)") }
}
if ($result.health.capacity) {
    $cap = $result.health.capacity
    Write-Check 'concurrency guard' ($cap.max_concurrent_jobs -ge 1) ("max_concurrent_jobs=$($cap.max_concurrent_jobs), active=$($cap.active_jobs)")
}

Write-Host ("[2/4] listener {0}:{1}" -f $config.lan_ip, $httpsPort)
$listener = @(Get-NetTCPConnection -State Listen -ErrorAction SilentlyContinue |
    Where-Object { [int]$_.LocalPort -eq $httpsPort -and $_.LocalAddress -eq $config.lan_ip })
if ($listener.Count -gt 0) {
    Write-Check 'HTTPS listener' $true ('pid ' + $listener[0].OwningProcess)
} else {
    Write-Check 'HTTPS listener' $false 'nothing bound to this address'
    $problems.Add('https listener missing')
}

Write-Host ("[3/4] firewall {0} -> {1}:{2}" -f $config.bridge_ip, $config.lan_ip, $httpsPort)
$rule = Get-FirewallRule $taskName
$caddy = (Resolve-Path -LiteralPath (Join-Path $root 'bin\caddy\caddy.exe')).Path
if (-not $rule) {
    Write-Check ("rule {0}" -f $taskName) $false 'not found'
    $problems.Add('firewall rule missing')
} else {
    $checks = @(
        @{ label = 'enabled'; ok = [bool]$rule.Enabled },
        @{ label = 'inbound'; ok = ([int]$rule.Direction -eq 1) },
        @{ label = 'allow'; ok = ([int]$rule.Action -eq 1) },
        @{ label = 'private profile'; ok = ((([int]$rule.Profiles) -band 2) -eq 2) },
        @{ label = 'tcp'; ok = ([int]$rule.Protocol -eq 6) },
        @{ label = 'local port'; ok = ($rule.LocalPorts -match "(^|,)$httpsPort(,|$)") },
        @{ label = 'local address'; ok = ($rule.LocalAddresses -match [regex]::Escape($config.lan_ip)) },
        @{ label = 'remote address'; ok = ($rule.RemoteAddresses -match [regex]::Escape($config.bridge_ip)) },
        @{ label = 'caddy program'; ok = ($rule.ApplicationName -eq $caddy) }
    )
    $bad = @($checks | Where-Object { -not $_.ok } | ForEach-Object { $_.label })
    $detail = if ($bad.Count -gt 0) { 'wrong: ' + ($bad -join ', ') } else { 'bridge-only, caddy-only' }
    Write-Check ("rule {0}" -f $taskName) ($bad.Count -eq 0) $detail
    if ($bad.Count -gt 0) { $problems.Add('firewall rule incomplete: ' + ($bad -join ', ')) }
}

Write-Host ("[4/4] autostart task {0}" -f $taskName)
$task = $null
try { $task = Get-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue } catch { }
$autostartOk = $false
if ($task) {
    $actionOk = @($task.Actions | Where-Object { $_.Arguments -and $_.Arguments.Contains('03-Start.ps1') -and $_.Arguments.Contains($root) }).Count -gt 0
    $logonOk = @($task.Triggers | Where-Object { $_.CimClass.CimClassName -eq 'MSFT_TaskLogonTrigger' }).Count -gt 0
    $repeat = @($task.Triggers | Where-Object { $_.Repetition -and $_.Repetition.Interval -and $_.Repetition.Interval -ne 'PT0S' })
    $autostartOk = ($actionOk -and $logonOk)
    Write-Check 'logon trigger + 03-Start.ps1 action' $autostartOk ''
    Write-Check 'crash watchdog' ($repeat.Count -gt 0) $(if ($repeat.Count -gt 0) { $repeat[0].Repetition.Interval } else { 'reinstall 07 (1.0.1 adds it)' })
} else {
    Write-Check 'task installed' $false 'not found'
}
if (-not $autostartOk) {
    if ($AllowNoAutostart) { Write-Host '      WARN autostart missing (-AllowNoAutostart given)' -ForegroundColor Yellow }
    else { $problems.Add('autostart task missing') }
}

if ($problems.Count -gt 0) {
    Write-Host ''
    Write-Host ('deployment: INCOMPLETE - ' + ($problems -join '; ')) -ForegroundColor Red
    Write-Host '  firewall  -> run 02-Enable-Firewall.ps1 from an Administrator window'
    Write-Host '  autostart -> run 07-Install-Logon-Task.ps1 (the node stays offline after a reboot without it)'
    Write-Host '  listener  -> run 03-Start.ps1 and inspect state\*.stderr.log'
    exit 2
}
Write-Host ''
Write-Host 'deployment: complete (HTTPS self-test, listener, firewall and autostart verified)'
