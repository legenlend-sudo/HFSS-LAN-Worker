# Meter-WriteVolume.ps1
# Measure per-task write volume for the HFSS worker.
# - sum of cumulative IO Write Bytes of ansysedt / HFSSCOMENGINE / hf3d processes
# - peak size of each job directory (results, before bridge ack deletes it)
# - peak size of state\aedt_temp (AEDT scratch)
param(
    [int]$TimeoutSeconds = 1500,
    [string]$WorkerRoot = $PSScriptRoot,
    [string]$Out = (Join-Path $PSScriptRoot 'state\write-meter.json')
)

$ErrorActionPreference = 'SilentlyContinue'
$jobsDir = Join-Path $WorkerRoot 'state\worker\jobs'
$tempDir = Join-Path $WorkerRoot 'state\aedt_temp'

function Get-SolverWriteBytes {
    $total = 0
    foreach ($p in @('ansysedt*', 'hfsscomengine*', 'hf3d*')) {
        try {
            $s = (Get-Counter "\Process($p)\IO Write Bytes" -ErrorAction Stop).CounterSamples
            $total += ($s | Measure-Object CookedValue -Sum).Sum
        } catch { }
    }
    return [int64]$total
}

function Get-DirBytes($path) {
    if (-not (Test-Path $path)) { return 0 }
    $sum = (Get-ChildItem -LiteralPath $path -Recurse -File -ErrorAction SilentlyContinue | Measure-Object Length -Sum).Sum
    if ($null -eq $sum) { return 0 }
    return [int64]$sum
}

function Get-RunningJobs {
    $list = @()
    Get-ChildItem -LiteralPath $jobsDir -Directory -ErrorAction SilentlyContinue | ForEach-Object {
        $st = Join-Path $_.FullName 'status.json'
        if (Test-Path $st) {
            $o = Get-Content $st -Raw | ConvertFrom-Json
            if ($o.status -eq 'running') {
                $list += [pscustomobject]@{ Id = $o.job_id; Desc = $o.description; Started = $o.started_at; Dir = $_.FullName }
            }
        }
    }
    return $list
}

$start = Get-Date
$base = Get-SolverWriteBytes
$maxDir = @{}
$maxTemp = 0
$lastSample = Get-Date

while (((Get-Date) - $start).TotalSeconds -lt $TimeoutSeconds) {
    $running = Get-RunningJobs
    if ($running.Count -eq 0 -and ((Get-Date) - $start).TotalSeconds -gt 20) { break }
    foreach ($j in $running) {
        $sz = Get-DirBytes $j.Dir
        if (-not $maxDir.ContainsKey($j.Id) -or $sz -gt $maxDir[$j.Id].Bytes) {
            $maxDir[$j.Id] = [pscustomobject]@{ Desc = $j.Desc; Bytes = $sz; Started = $j.Started }
        }
    }
    $tsz = Get-DirBytes $tempDir
    if ($tsz -gt $maxTemp) { $maxTemp = $tsz }
    Start-Sleep -Seconds 5
}

$end = Get-Date
$final = Get-SolverWriteBytes
$result = [pscustomobject]@{
    started_at = $start.ToString('s')
    ended_at = $end.ToString('s')
    duration_seconds = [math]::Round(($end - $start).TotalSeconds)
    solver_write_bytes_baseline = $base
    solver_write_bytes_final = $final
    solver_write_MB_delta = [math]::Round(($final - $base) / 1MB, 1)
    aedt_temp_peak_MB = [math]::Round($maxTemp / 1MB, 1)
    jobs = @($maxDir.Keys | ForEach-Object {
        [pscustomobject]@{ job_id = $_; description = $maxDir[$_].Desc; peak_dir_MB = [math]::Round($maxDir[$_].Bytes / 1MB, 1); started_at = $maxDir[$_].Started }
    })
}
$result | ConvertTo-Json -Depth 4 | Set-Content -LiteralPath $Out -Encoding UTF8
$result | ConvertTo-Json -Depth 4


