param([switch]$Force)
$ErrorActionPreference = 'Stop'
# Do not hand the bridge a connection package for a node that is firewalled off or
# will disappear at the next reboot. Preflight the two failures seen in the field,
# and require -Force to export anyway.
$root = $PSScriptRoot
$python = Join-Path $root 'runtime\python\python.exe'
$configPath = Join-Path $root 'config\deployment.json'
if (-not (Test-Path -LiteralPath $configPath)) {
    throw 'No config\deployment.json; run 00-Setup.ps1 and 01-Configure.ps1 first.'
}
$config = Get-Content -LiteralPath $configPath -Encoding UTF8 -Raw | ConvertFrom-Json
$taskName = "HFSS-LAN-Worker-$($config.worker_id)"
$problems = New-Object System.Collections.Generic.List[string]

$task = $null
try { $task = Get-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue } catch { }
if (-not $task) {
    $problems.Add('no autostart task: after a reboot the bridge sees 8443 time out until someone logs in and runs 03-Start.ps1')
}

$rule = $null
try {
    $policy = New-Object -ComObject HNetCfg.FwPolicy2
    foreach ($candidate in $policy.Rules) { if ($candidate.Name -eq $taskName) { $rule = $candidate; break } }
} catch { }
if (-not $rule -or -not $rule.Enabled) {
    $problems.Add(('firewall rule {0} is missing or disabled: the bridge cannot reach {1}:{2}' -f $taskName, $config.lan_ip, $config.https_port))
}

if ($problems.Count -gt 0) {
    Write-Host 'Preflight found problems that will make this connection package unusable:'
    foreach ($problem in $problems) { Write-Host ('  - ' + $problem) -ForegroundColor Yellow }
    if (-not $Force) {
        throw 'Refusing to export. Run 02-Enable-Firewall.ps1 / 07-Install-Logon-Task.ps1 first, or pass -Force to export anyway.'
    }
    Write-Host 'Continuing because -Force was given.' -ForegroundColor Yellow
}

& $python -B -m hfss_direct_worker.deployment export
if ($LASTEXITCODE -ne 0) { throw 'Connection export failed.' }
Write-Host 'Copy ONLY bridge-connection back to the bridge machine using your trusted disk.'
