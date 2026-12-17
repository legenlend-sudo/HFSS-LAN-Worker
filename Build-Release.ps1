# Build-Release.ps1 - regenerate SHA256SUMS.txt and build full + code-only release archives.
# Ensures no machine-specific state, tokens, certificates, or __pycache__ leak into releases.
param(
    [string]$OutDir = ''
)

$ErrorActionPreference = 'Stop'
$root = (Resolve-Path -LiteralPath $PSScriptRoot).Path
if (-not $OutDir) { $OutDir = Join-Path $root 'dist' }

$version = (Get-Content -LiteralPath (Join-Path $root 'VERSION') -Encoding UTF8 | Where-Object { $_.Trim() } | Select-Object -First 1).Trim()
if (-not $version) { throw 'Cannot read version from VERSION file.' }

# Clean any stray __pycache__ in source packages
foreach ($pkg in @('hfss_direct_worker', 'hfss_executor', 'tests')) {
    $pkgPath = Join-Path $root $pkg
    if (Test-Path -LiteralPath $pkgPath) {
        Get-ChildItem -LiteralPath $pkgPath -Directory -Recurse -Filter '__pycache__' -ErrorAction SilentlyContinue |
            Remove-Item -Recurse -Force
    }
}

$excludeTop = @('state', 'bridge-connection', 'backups', 'dist', '.git', '.github')
$excludeFiles = @('SHA256SUMS.txt', 'fleet-defaults.json')
$excludeConfigFiles = @('deployment.json', 'worker.json', 'Caddyfile')

function Get-PackageFiles([bool]$IncludeRuntime) {
    $results = New-Object System.Collections.Generic.List[string]
    Get-ChildItem -LiteralPath $root -Recurse -File | ForEach-Object {
        $rel = $_.FullName.Substring($root.Length + 1).Replace('\', '/')
        $parts = $rel.Split('/')
        if ($excludeTop -contains $parts[0]) { return }
        if ($rel -match '(^|/)__pycache__(/|$)' -or $rel.EndsWith('.pyc')) { return }
        if ($parts.Count -eq 1 -and ($excludeFiles -contains $parts[0] -or $parts[0].EndsWith('.zip'))) { return }
        if ($parts[0] -eq 'config' -and $parts.Count -eq 2 -and ($excludeConfigFiles -contains $parts[1])) { return }
        if (-not $IncludeRuntime -and ($parts[0] -eq 'runtime' -or $parts[0] -eq 'bin')) { return }
        $results.Add($rel)
    }
    return @($results | Sort-Object)
}

function Get-FileSha256([string]$Path) {
    return (Get-FileHash -LiteralPath $Path -Algorithm SHA256).Hash.ToLowerInvariant()
}

# 1) Regenerate SHA256SUMS.txt covering all full-package files
$fullFiles = Get-PackageFiles $true
$sumLines = New-Object System.Collections.Generic.List[string]
foreach ($rel in $fullFiles) {
    $abs = Join-Path $root ($rel.Replace('/', '\'))
    $hash = Get-FileSha256 $abs
    $sumLines.Add("$hash  $rel")
}
$sumPath = Join-Path $root 'SHA256SUMS.txt'
[IO.File]::WriteAllText($sumPath, ($sumLines -join "`r`n") + "`r`n", (New-Object Text.UTF8Encoding($false)))
Write-Host "Updated SHA256SUMS.txt ($($fullFiles.Count) files)."

# 2) Verify immediately using Verify-Package.ps1
& (Join-Path $root 'Verify-Package.ps1')

# 3) Build archives into dist\
New-Item -ItemType Directory -Force -Path $OutDir | Out-Null
$fullZip = Join-Path $OutDir "HFSS-LAN-Worker-$version-Windows-x64.zip"
$codeZip = Join-Path $OutDir "HFSS-LAN-Worker-$version-code.zip"

Add-Type -AssemblyName System.IO.Compression
Add-Type -AssemblyName System.IO.Compression.FileSystem

function New-ZipFromList([string[]]$RelPaths, [string]$ZipPath, [string]$PrefixDir) {
    if (Test-Path -LiteralPath $ZipPath) { Remove-Item -LiteralPath $ZipPath -Force }
    $zip = [IO.Compression.ZipFile]::Open($ZipPath, [IO.Compression.ZipArchiveMode]::Create)
    try {
        foreach ($rel in $RelPaths) {
            $abs = Join-Path $root ($rel.Replace('/', '\'))
            $entryName = if ($PrefixDir) { "$PrefixDir/$rel" } else { $rel }
            [IO.Compression.ZipFileExtensions]::CreateEntryFromFile(
                $zip, $abs, $entryName, [IO.Compression.CompressionLevel]::Optimal
            ) | Out-Null
        }
    } finally {
        $zip.Dispose()
    }
}

$fullWithSums = @($fullFiles) + @('SHA256SUMS.txt')
$codeFiles = Get-PackageFiles $false

New-ZipFromList $fullWithSums $fullZip "HFSS-LAN-Worker-$version"
New-ZipFromList $codeFiles $codeZip "HFSS-LAN-Worker-$version-code"

$manifest = [ordered]@{
    name       = 'HFSS-LAN-Worker'
    version    = $version
    build_date = (Get-Date).ToString('yyyy-MM-dd')
    protocol   = 'hfss-worker/1'
    packages   = @(
        [ordered]@{
            kind   = 'full'
            file   = (Split-Path -Leaf $fullZip)
            bytes  = (Get-Item -LiteralPath $fullZip).Length
            sha256 = (Get-FileSha256 $fullZip)
        },
        [ordered]@{
            kind   = 'code'
            file   = (Split-Path -Leaf $codeZip)
            bytes  = (Get-Item -LiteralPath $codeZip).Length
            sha256 = (Get-FileSha256 $codeZip)
        }
    )
}
$manifestPath = Join-Path $OutDir 'release-manifest.json'
[IO.File]::WriteAllText($manifestPath, (($manifest | ConvertTo-Json -Depth 5) + "`r`n"), (New-Object Text.UTF8Encoding($false)))

Write-Host ''
Write-Host "Built v$version release artifacts in ${OutDir}:" -ForegroundColor Green
foreach ($pkg in $manifest.packages) {
    Write-Host ("  - {0}  ({1:N1} KB)  sha256={2}" -f $pkg.file, ($pkg.bytes / 1KB), ($pkg.sha256.Substring(0, 16) + '...'))
}
Write-Host "  - release-manifest.json"
