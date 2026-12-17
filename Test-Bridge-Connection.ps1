param([Parameter(Mandatory=$true)][string]$Connection)
$ErrorActionPreference = 'Stop'
& (Join-Path $PSScriptRoot 'runtime\python\python.exe') -B -m hfss_direct_worker.deployment probe `
    --connection (Resolve-Path -LiteralPath $Connection).Path --smoke
if ($LASTEXITCODE -ne 0) { throw 'Bridge-to-worker HTTPS verification failed.' }
