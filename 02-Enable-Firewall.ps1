$ErrorActionPreference = 'Stop'
$identity = [Security.Principal.WindowsIdentity]::GetCurrent()
$principal = New-Object Security.Principal.WindowsPrincipal($identity)
if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    throw 'Run this script from an Administrator PowerShell window.'
}
$config = Get-Content -LiteralPath (Join-Path $PSScriptRoot 'config\deployment.json') -Encoding UTF8 -Raw | ConvertFrom-Json
$remoteIp = [Net.IPAddress]::Parse($config.lan_ip)
$bridgeIp = [Net.IPAddress]::Parse($config.bridge_ip)
if ($remoteIp.AddressFamily -ne 'InterNetwork' -or $bridgeIp.AddressFamily -ne 'InterNetwork') {
    throw 'Configure the real LAN IPv4 addresses first.'
}
if ($config.worker_id -notmatch '^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$') { throw 'Invalid worker_id' }
if ($config.https_port -lt 1024 -or $config.https_port -gt 65535) { throw 'Invalid HTTPS port' }
$ruleName = "HFSS-LAN-Worker-$($config.worker_id)"
$caddy = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot 'bin\caddy\caddy.exe')).Path
if (Get-NetFirewallRule -Name $ruleName -ErrorAction SilentlyContinue) {
    Remove-NetFirewallRule -Name $ruleName
}
New-NetFirewallRule -Name $ruleName -DisplayName $ruleName -Direction Inbound -Action Allow `
    -Protocol TCP -LocalPort $config.https_port -LocalAddress $config.lan_ip `
    -RemoteAddress $config.bridge_ip -Program $caddy -Profile Private,Domain | Out-Null
Write-Host "Allowed only $($config.bridge_ip) -> $($config.lan_ip):$($config.https_port) on Private/Domain networks."
