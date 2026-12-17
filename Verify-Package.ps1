$ErrorActionPreference = 'Stop'
$separator = [IO.Path]::DirectorySeparatorChar
$root = (Resolve-Path -LiteralPath $PSScriptRoot).Path.TrimEnd($separator)
$count = 0
foreach ($line in (Get-Content -LiteralPath (Join-Path $root 'SHA256SUMS.txt') -Encoding UTF8)) {
    if ($line -notmatch '^([0-9a-fA-F]{64})  (.+)$') { throw 'Invalid checksum manifest line' }
    $expected = $Matches[1]
    $relative = $Matches[2].Replace('/', $separator)
    $path = [IO.Path]::GetFullPath((Join-Path $root $relative))
    if (-not $path.StartsWith($root + $separator, [StringComparison]::OrdinalIgnoreCase)) {
        throw 'Checksum path escapes the bundle directory'
    }
    $sha = [Security.Cryptography.SHA256]::Create()
    $stream = [IO.File]::OpenRead($path)
    try { $actual = [BitConverter]::ToString($sha.ComputeHash($stream)).Replace('-', '') }
    finally { $stream.Dispose(); $sha.Dispose() }
    if ($actual -ne $expected) { throw "Checksum mismatch: $relative" }
    $count++
}
Write-Host "Verified $count package files."
