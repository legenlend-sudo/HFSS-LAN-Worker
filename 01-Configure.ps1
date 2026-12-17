$ErrorActionPreference = 'Stop'
$bundleRoot = $PSScriptRoot
$config = Join-Path $bundleRoot 'config\deployment.json'
if (-not (Test-Path -LiteralPath $config)) {
    Copy-Item -LiteralPath (Join-Path $bundleRoot 'config\deployment.example.json') -Destination $config
    Write-Host "Created $config"
    Write-Host 'Edit LAN IPs, worker identity and HFSS installation settings, then run this script again.'
    exit 1
}
& (Join-Path $bundleRoot 'runtime\python\python.exe') -B -m hfss_direct_worker.deployment configure
if ($LASTEXITCODE -ne 0) { throw 'Configuration failed. See the message above.' }
