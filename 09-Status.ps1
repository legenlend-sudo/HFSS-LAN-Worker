$ErrorActionPreference = 'Stop'
# Liveness-checked status. state\launcher.json keeps "running": true when the process
# was killed by a reboot, so the raw file lies; deployment status verifies the pid.
& (Join-Path $PSScriptRoot 'runtime\python\python.exe') -B -m hfss_direct_worker.deployment status
if ($LASTEXITCODE -ne 0) { throw 'Status check failed.' }
