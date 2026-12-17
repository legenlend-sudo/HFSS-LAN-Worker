# Upgrade-Worker.ps1 - in-place upgrade for HFSS-LAN-Worker (offline zip or GitHub Release).
# Preserves config\deployment.json, state\ (token, CA, jobs, logs), and bridge-connection\.
# Automatically backs up previous code and rolls back if post-upgrade 04-Test.ps1 fails.
#
# Examples:
#   .\Upgrade-Worker.ps1 -Package .\HFSS-LAN-Worker-1.1.0-code.zip
#   .\Upgrade-Worker.ps1 -FromGitHub -Repo owner/hfss-lan-worker
#   .\Upgrade-Worker.ps1 -FromGitHub -Repo owner/hfss-lan-worker -Tag v1.1.0
param(
    [string]$Package = '',
    [switch]$FromGitHub,
    [string]$Repo = '',
    [string]$Tag = '',
    [int]$DrainTimeoutSeconds = 300,
    [switch]$ForceStop,
    [switch]$SkipTest
)

$ErrorActionPreference = 'Stop'
$root = $PSScriptRoot
$python = Join-Path $root 'runtime\python\python.exe'
$versionPath = Join-Path $root 'VERSION'
$currentVersion = 'unknown'
if (Test-Path -LiteralPath $versionPath) {
    $first = (Get-Content -LiteralPath $versionPath -Encoding UTF8 | Where-Object { $_.Trim() } | Select-Object -First 1)
    if ($first) { $currentVersion = $first.Trim() }
}

if (-not $Package -and -not $FromGitHub) {
    throw 'Specify either -Package <path-to-zip> (offline) or -FromGitHub -Repo <owner/repo>.'
}

$staging = Join-Path ([IO.Path]::GetTempPath()) ('hfss-worker-upgrade-' + [Guid]::NewGuid().ToString('N').Substring(0, 10))
New-Item -ItemType Directory -Force -Path $staging | Out-Null

try {
    if ($FromGitHub) {
        if (-not $Repo) { throw '-Repo <owner/repo> is required when using -FromGitHub.' }
        $api = if ($Tag) { "https://api.github.com/repos/$Repo/releases/tags/$Tag" } else { "https://api.github.com/repos/$Repo/releases/latest" }
        Write-Host "Checking GitHub release: $api"
        $headers = @{ 'User-Agent' = 'HFSS-LAN-Worker-Updater'; 'Accept' = 'application/vnd.github+json' }
        $release = Invoke-RestMethod -Uri $api -Headers $headers -TimeoutSec 20
        $codeAsset = $release.assets | Where-Object { $_.name -like '*-code.zip' } | Select-Object -First 1
        if (-not $codeAsset) {
            $codeAsset = $release.assets | Where-Object { $_.name -like '*.zip' } | Select-Object -First 1
        }
        if (-not $codeAsset) { throw "No .zip asset found on release $($release.tag_name)." }
        $Package = Join-Path $staging $codeAsset.name
        Write-Host "Downloading $($codeAsset.name)..."
        Invoke-WebRequest -Uri $codeAsset.browser_download_url -OutFile $Package -Headers $headers -TimeoutSec 120
        $manifestAsset = $release.assets | Where-Object { $_.name -eq 'release-manifest.json' } | Select-Object -First 1
        if ($manifestAsset) {
            $manifestPath = Join-Path $staging 'release-manifest.json'
            Invoke-WebRequest -Uri $manifestAsset.browser_download_url -OutFile $manifestPath -Headers $headers -TimeoutSec 30
            $manifest = Get-Content -LiteralPath $manifestPath -Raw -Encoding UTF8 | ConvertFrom-Json
            $expected = $null
            foreach ($entry in @($manifest.packages)) {
                if ($entry.file -eq $codeAsset.name) { $expected = $entry.sha256; break }
            }
            if ($expected) {
                $actual = (Get-FileHash -LiteralPath $Package -Algorithm SHA256).Hash.ToLowerInvariant()
                if ($actual -ne $expected.ToLowerInvariant()) {
                    throw "Downloaded package SHA-256 mismatch! Expected $expected, got $actual"
                }
                Write-Host "Verified download SHA-256: $actual"
            }
        }
    }

    $packageResolved = (Resolve-Path -LiteralPath $Package).Path
    $extractDir = Join-Path $staging 'extracted'
    Expand-Archive -LiteralPath $packageResolved -DestinationPath $extractDir -Force

    # Handle zip with either root files directly or a single top-level directory
    $srcRoot = $extractDir
    if (-not (Test-Path -LiteralPath (Join-Path $srcRoot 'VERSION'))) {
        $dirs = @(Get-ChildItem -LiteralPath $extractDir -Directory)
        if ($dirs.Count -eq 1 -and (Test-Path -LiteralPath (Join-Path $dirs[0].FullName 'VERSION'))) {
            $srcRoot = $dirs[0].FullName
        } else {
            throw 'Invalid upgrade package: VERSION file not found.'
        }
    }
    if (-not (Test-Path -LiteralPath (Join-Path $srcRoot 'hfss_direct_worker')) -or
        -not (Test-Path -LiteralPath (Join-Path $srcRoot 'hfss_executor'))) {
        throw 'Invalid upgrade package: missing hfss_direct_worker or hfss_executor.'
    }

    $newVersion = (Get-Content -LiteralPath (Join-Path $srcRoot 'VERSION') -Encoding UTF8 | Where-Object { $_.Trim() } | Select-Object -First 1).Trim()
    Write-Host "Upgrading HFSS-LAN-Worker: $currentVersion -> $newVersion" -ForegroundColor Cyan

    # Drain active jobs if worker is running
    $wasRunning = $false
    if (Test-Path -LiteralPath (Join-Path $root 'config\deployment.json')) {
        try {
            $stRaw = & $python -B -m hfss_direct_worker.deployment status 2>$null
            if ($LASTEXITCODE -eq 0 -and $stRaw) {
                $st = ($stRaw -join "`n") | ConvertFrom-Json
                $wasRunning = [bool]$st.running
                if ($wasRunning -and -not $ForceStop -and $st.health -and $st.health.capacity -and [int]$st.health.capacity.active_jobs -gt 0) {
                    Write-Host "Waiting up to ${DrainTimeoutSeconds}s for $($st.health.capacity.active_jobs) active job(s) to finish..." -ForegroundColor Yellow
                    $deadline = (Get-Date).AddSeconds($DrainTimeoutSeconds)
                    while ((Get-Date) -lt $deadline) {
                        Start-Sleep -Seconds 5
                        $stRaw = & $python -B -m hfss_direct_worker.deployment status 2>$null
                        if ($LASTEXITCODE -ne 0) { break }
                        $st = ($stRaw -join "`n") | ConvertFrom-Json
                        if (-not $st.running -or -not $st.health.capacity -or [int]$st.health.capacity.active_jobs -eq 0) { break }
                    }
                }
            }
        } catch { }
    }

    if ($wasRunning) {
        Write-Host 'Stopping running worker...'
        & (Join-Path $root '06-Stop.ps1')
    }

    # Backup previous code & scripts (never touch state/ or config/deployment.json)
    $stamp = (Get-Date).ToString('yyyyMMdd-HHmmss')
    $backupDir = Join-Path $root "backups\${currentVersion}_${stamp}"
    New-Item -ItemType Directory -Force -Path $backupDir | Out-Null

    $codeDirs = @('hfss_direct_worker', 'hfss_executor', 'tests')
    foreach ($dir in $codeDirs) {
        $p = Join-Path $root $dir
        if (Test-Path -LiteralPath $p) {
            Copy-Item -LiteralPath $p -Destination (Join-Path $backupDir $dir) -Recurse -Force
        }
    }
    Get-ChildItem -LiteralPath $root -File | Where-Object {
        $_.Extension -in '.ps1', '.cmd', '.md', '.txt', '.json' -or $_.Name -eq 'VERSION'
    } | ForEach-Object {
        Copy-Item -LiteralPath $_.FullName -Destination (Join-Path $backupDir $_.Name) -Force
    }
    if (Test-Path -LiteralPath (Join-Path $root 'config\deployment.example.json')) {
        New-Item -ItemType Directory -Force -Path (Join-Path $backupDir 'config') | Out-Null
        Copy-Item -LiteralPath (Join-Path $root 'config\deployment.example.json') -Destination (Join-Path $backupDir 'config\deployment.example.json') -Force
    }
    Write-Host "Backed up previous code to: $backupDir"

    try {
        # Apply new code directories
        foreach ($dir in $codeDirs) {
            $src = Join-Path $srcRoot $dir
            $dst = Join-Path $root $dir
            if (Test-Path -LiteralPath $src) {
                if (Test-Path -LiteralPath $dst) { Remove-Item -LiteralPath $dst -Recurse -Force }
                Copy-Item -LiteralPath $src -Destination $dst -Recurse -Force
            }
        }
        # Apply top-level scripts & metadata (skip deployment.json, state, bridge-connection, zips)
        Get-ChildItem -LiteralPath $srcRoot -File | Where-Object {
            $_.Extension -in '.ps1', '.cmd', '.md', '.txt', '.json' -or $_.Name -eq 'VERSION'
        } | ForEach-Object {
            if ($_.Name -eq 'fleet-defaults.json') { return }
            Copy-Item -LiteralPath $_.FullName -Destination (Join-Path $root $_.Name) -Force
        }
        if (Test-Path -LiteralPath (Join-Path $srcRoot 'config\deployment.example.json')) {
            Copy-Item -LiteralPath (Join-Path $srcRoot 'config\deployment.example.json') -Destination (Join-Path $root 'config\deployment.example.json') -Force
        }
        # Optional runtime/caddy update only if included in a full package
        foreach ($binDir in @('bin', 'runtime')) {
            $src = Join-Path $srcRoot $binDir
            if (Test-Path -LiteralPath $src) {
                Copy-Item -LiteralPath $src -Destination $root -Recurse -Force
            }
        }

        # Backfill any newly added fields in config\deployment.json without overwriting user values
        $depPath = Join-Path $root 'config\deployment.json'
        $exPath = Join-Path $root 'config\deployment.example.json'
        if ((Test-Path -LiteralPath $depPath) -and (Test-Path -LiteralPath $exPath)) {
            $dep = Get-Content -LiteralPath $depPath -Raw -Encoding UTF8 | ConvertFrom-Json
            $ex = Get-Content -LiteralPath $exPath -Raw -Encoding UTF8 | ConvertFrom-Json
            $changed = $false
            foreach ($prop in $ex.PSObject.Properties) {
                if ($null -eq $dep.PSObject.Properties[$prop.Name]) {
                    $dep | Add-Member -MemberType NoteProperty -Name $prop.Name -Value $prop.Value
                    $changed = $true
                }
            }
            if ($changed) {
                $json = $dep | ConvertTo-Json
                [IO.File]::WriteAllText($depPath, $json + "`r`n", (New-Object Text.UTF8Encoding($false)))
                Write-Host 'Updated config\deployment.json with new default settings.'
            }
        }

        if (Test-Path -LiteralPath $depPath) {
            & (Join-Path $root '01-Configure.ps1')
            if ($wasRunning) {
                & (Join-Path $root '03-Start.ps1')
                if (-not $SkipTest) {
                    & (Join-Path $root '04-Test.ps1')
                    if ($LASTEXITCODE -and $LASTEXITCODE -ne 0) { throw 'Post-upgrade 04-Test.ps1 failed.' }
                }
            }
        }
        Write-Host "Upgrade succeeded: $currentVersion -> $newVersion" -ForegroundColor Green
    } catch {
        Write-Host "Upgrade failed ($($_.Exception.Message)); rolling back to $currentVersion..." -ForegroundColor Red
        try { & (Join-Path $root '06-Stop.ps1') } catch { }
        foreach ($dir in $codeDirs) {
            $bak = Join-Path $backupDir $dir
            $dst = Join-Path $root $dir
            if (Test-Path -LiteralPath $bak) {
                if (Test-Path -LiteralPath $dst) { Remove-Item -LiteralPath $dst -Recurse -Force }
                Copy-Item -LiteralPath $bak -Destination $dst -Recurse -Force
            }
        }
        Get-ChildItem -LiteralPath $backupDir -File | ForEach-Object {
            Copy-Item -LiteralPath $_.FullName -Destination (Join-Path $root $_.Name) -Force
        }
        if (Test-Path -LiteralPath (Join-Path $backupDir 'config\deployment.example.json')) {
            Copy-Item -LiteralPath (Join-Path $backupDir 'config\deployment.example.json') -Destination (Join-Path $root 'config\deployment.example.json') -Force
        }
        if (Test-Path -LiteralPath (Join-Path $root 'config\deployment.json')) {
            try { & (Join-Path $root '01-Configure.ps1') } catch { }
            if ($wasRunning) { try { & (Join-Path $root '03-Start.ps1') } catch { } }
        }
        throw
    }
} finally {
    Remove-Item -LiteralPath $staging -Recurse -Force -ErrorAction SilentlyContinue
}
