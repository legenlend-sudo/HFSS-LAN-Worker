# Clean-WorkerTemp.ps1
# Remove AEDT temp leftovers left by the HFSS worker (relay only: results must not stay locally).
# For hfss_<host>_<pid>.pjt directories, checks whether <pid> is still alive instead of relying
# blindly on file age, so long-running solves are never touched while crashed solves clean fast.
param(
    [int]$MinAgeMinutes = 60,
    [string]$Root = '',
    [switch]$DryRun
)

$ErrorActionPreference = 'Stop'
if (-not $Root) { $Root = Join-Path $PSScriptRoot 'state\aedt_temp' }
if (-not (Test-Path -LiteralPath $Root)) {
    Write-Host "Temp directory does not exist yet: $Root"
    return
}
$log = Join-Path $PSScriptRoot 'state\cleanup.log'
$cut = (Get-Date).AddMinutes(-$MinAgeMinutes)
$pjtGrace = (Get-Date).AddSeconds(-30)
$freed = 0L
$removed = 0
$skippedAlive = 0
$errors = 0

function Test-PidAlive([int]$ProcessId) {
    if ($ProcessId -le 0) { return $false }
    try {
        $null = Get-Process -Id $ProcessId -ErrorAction Stop
        return $true
    } catch {
        return $false
    }
}

function Remove-Target($item) {
    $size = (Get-ChildItem -LiteralPath $item.FullName -Recurse -File -ErrorAction SilentlyContinue | Measure-Object Length -Sum).Sum
    if ($null -eq $size) { $size = 0 }
    if ($DryRun) {
        Write-Host ("[dry] {0}  {1:N1} MB" -f $item.FullName, ($size / 1MB))
        return
    }
    try {
        Remove-Item -LiteralPath $item.FullName -Recurse -Force -ErrorAction Stop
        $script:freed += $size
        $script:removed++
    } catch {
        $script:errors++
        Write-Host ("FAILED {0}: {1}" -f $item.FullName, $_.Exception.Message)
    }
}

# 1) AEDT per-process project temp dirs: hfss_<host>_<pid>.pjt (PID-aware!)
Get-ChildItem -LiteralPath $Root -Directory -Filter 'hfss_*.pjt' -ErrorAction SilentlyContinue | ForEach-Object {
    if ($_.Name -match '_(\d+)\.pjt$') {
        $procId = [int]$Matches[1]
        if (Test-PidAlive $procId) {
            $script:skippedAlive++
            return
        }
        if ($_.LastWriteTime -lt $pjtGrace) {
            Remove-Target $_
        }
    } elseif ($_.LastWriteTime -lt $cut) {
        Remove-Target $_
    }
}

# 2) Worker per-job isolated temp dirs older than MinAgeMinutes (normally removed on job exit)
Get-ChildItem -LiteralPath $Root -Directory -Filter 'job_*' -ErrorAction SilentlyContinue |
    Where-Object { $_.LastWriteTime -lt $cut } | ForEach-Object { Remove-Target $_ }

# 3) AEDT numeric scratch dirs: e.g. 01AD649217947157813
Get-ChildItem -LiteralPath $Root -Directory -ErrorAction SilentlyContinue |
    Where-Object { $_.Name -match '^[0-9A-F]{8,}\d+$' -and $_.LastWriteTime -lt $cut } |
    ForEach-Object { Remove-Target $_ }

# 4) AEDT stray config / temp files
Get-ChildItem -LiteralPath $Root -File -ErrorAction SilentlyContinue |
    Where-Object { $_.Extension -in '.cfg', '.TMP', '.tmp' -and $_.LastWriteTime -lt $cut } |
    ForEach-Object { Remove-Target $_ }

# 5) empty AEDT helper dirs
foreach ($name in 'Maxwell', 'TwBError') {
    $p = Join-Path $Root $name
    if (Test-Path $p) {
        $files = Get-ChildItem -LiteralPath $p -Recurse -File -ErrorAction SilentlyContinue
        if ($files.Count -eq 0 -and (Get-Item $p).LastWriteTime -lt $cut) { Remove-Target (Get-Item $p) }
    }
}

$line = '{0}  removed={1}  skippedAlive={2}  freed={3:N1} MB  errors={4}  minAge={5}min' -f (Get-Date).ToString('yyyy-MM-dd HH:mm:ss'), $removed, $skippedAlive, ($freed / 1MB), $errors, $MinAgeMinutes
Write-Host $line
try { Add-Content -LiteralPath $log -Value $line -Encoding utf8 } catch { }
