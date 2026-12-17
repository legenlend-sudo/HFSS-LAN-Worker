$ErrorActionPreference = 'Stop'
& (Join-Path $PSScriptRoot 'runtime\python\python.exe') -B -m hfss_direct_worker.deployment stop
if ($LASTEXITCODE -ne 0) { throw 'Stop failed; inspect the state directory logs.' }
