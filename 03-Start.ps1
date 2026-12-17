$ErrorActionPreference = 'Stop'
# Wait for the Tailscale/LAN IP used by Caddy before starting, then retry startup.
# Without this, a boot-time start can race Tailscale and Caddy exits with:
#   listen tcp 100.64.0.2:8443: bind: The requested address is not valid in its context.
$root = $PSScriptRoot
$log = Join-Path $root 'state\startup.log'
function Write-StartLog([string]$message) {
    try { Add-Content -LiteralPath $log -Value ('{0}  {1}' -f (Get-Date).ToString('yyyy-MM-dd HH:mm:ss'), $message) -Encoding utf8 } catch { }
}

$configPath = Join-Path $root 'config\deployment.json'
$lanIp = $null
$workerId = $null
if (Test-Path $configPath) {
    try {
        $deployment = Get-Content -LiteralPath $configPath -Raw -Encoding UTF8 | ConvertFrom-Json
        $lanIp = $deployment.lan_ip
        $workerId = $deployment.worker_id
    } catch { }
}

function Test-LanIp([string]$ip) {
    if (-not $ip) { return $true }
    $addresses = [System.Net.NetworkInformation.NetworkInterface]::GetAllNetworkInterfaces() |
        ForEach-Object { $_.GetIPProperties().UnicastAddresses } |
        Where-Object { $_.Address.AddressFamily -eq [System.Net.Sockets.AddressFamily]::InterNetwork } |
        ForEach-Object { $_.Address.IPAddressToString }
    return ($addresses -contains $ip)
}

$requiredIps = New-Object System.Collections.Generic.List[string]
if ($lanIp) { $requiredIps.Add($lanIp) }
$caddyfile = Join-Path $root 'config\Caddyfile'
if (Test-Path -LiteralPath $caddyfile) {
    Get-Content -LiteralPath $caddyfile -ErrorAction SilentlyContinue | ForEach-Object {
        if ($_ -match '^\s*bind\s+(\d{1,3}(?:\.\d{1,3}){3})\s*$') {
            if (-not $requiredIps.Contains($Matches[1])) { $requiredIps.Add($Matches[1]) }
        }
    }
}

if ($requiredIps.Count -gt 0) {
    $deadline = (Get-Date).AddSeconds(300)
    while ((Get-Date) -lt $deadline) {
        $missing = @($requiredIps | Where-Object { -not (Test-LanIp $_) })
        if ($missing.Count -eq 0) {
            Write-StartLog ("Bound IP(s) ready: " + ($requiredIps -join ', '))
            break
        }
        Write-StartLog ("waiting for bound IP(s): " + ($missing -join ', ') + " (Tailscale/LAN not ready yet)")
        Start-Sleep -Seconds 5
    }
    $stillMissing = @($requiredIps | Where-Object { -not (Test-LanIp $_) })
    if ($stillMissing.Count -gt 0) {
        Write-StartLog ("bound IP(s) still missing after 300s (" + ($stillMissing -join ', ') + "); trying anyway")
    }
}

$python = Join-Path $root 'runtime\python\python.exe'
$started = $false
for ($attempt = 1; $attempt -le 3; $attempt++) {
    & $python -B -m hfss_direct_worker.deployment start
    if ($LASTEXITCODE -eq 0) { $started = $true; Write-StartLog "deployment start OK (attempt $attempt)"; break }
    Write-StartLog "deployment start failed (attempt $attempt)"
    Start-Sleep -Seconds 15
}
if (-not $started) { throw 'Startup failed after retries; inspect the state directory logs.' }

# A worker that does not come back after a reboot is a silent outage: say so loudly.
# 04-Test.ps1 turns this into a hard failure, and 05-Export-Connection.ps1 refuses to
# hand a connection package to the bridge until the task is installed.
$taskName = $null
if ($workerId) { $taskName = "HFSS-LAN-Worker-$workerId" }
$task = $null
if ($taskName) {
    try { $task = Get-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue } catch { }
}
if (-not $task) {
    Write-StartLog 'autostart: missing (the worker will not return after a reboot)'
    Write-Host ''
    Write-Host 'WARNING: no autostart task is installed for this worker.' -ForegroundColor Yellow
    Write-Host '         After a reboot or logoff the node stays offline until 03-Start.ps1 runs again;'
    Write-Host '         the bridge then sees 8443 time out and jobs queue up silently.'
    Write-Host '         Install it now: powershell -NoProfile -ExecutionPolicy Bypass -File .\07-Install-Logon-Task.ps1'
} else {
    Write-StartLog "autostart: $taskName installed"
}
