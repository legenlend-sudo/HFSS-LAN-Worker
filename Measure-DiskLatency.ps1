# Measure-DiskLatency.ps1
# 量化 SATA SSD 小写入延迟：系统计数器 + 合成小文件 flush 测试
# 用法: powershell -NoProfile -ExecutionPolicy Bypass -File .\Measure-DiskLatency.ps1
param(
    [int]$Seconds = 20,
    [string]$DiskInstance = '0 c: d:',
    [int]$SmallFiles = 60,
    [int]$SmallKB = 64,
    [string]$TestDir = (Join-Path $env:TEMP 'hfss-lan-lat-test')
)

$ErrorActionPreference = 'Stop'

function Get-CounterValue($samples, $pattern) {
    $v = ($samples | Where-Object { $_.Path -match $pattern } | Select-Object -First 1).CookedValue
    if ($null -eq $v) { return 0 } else { return $v }
}

# ---------- Phase A: 系统计数器 ----------
Write-Host "采样 $Seconds 秒（任务运行时更能反映真实负载）..."
$rows = @()
for ($i = 0; $i -lt $Seconds; $i++) {
    $s = (Get-Counter @(
        "\PhysicalDisk($DiskInstance)\% Disk Time",
        "\PhysicalDisk($DiskInstance)\Disk Writes/sec",
        "\PhysicalDisk($DiskInstance)\Disk Write Bytes/sec",
        "\PhysicalDisk($DiskInstance)\Avg. Disk sec/Write",
        "\PhysicalDisk($DiskInstance)\Current Disk Queue Length",
        "\Memory\Page Writes/sec",
        "\Memory\Available MBytes"
    ) -ErrorAction SilentlyContinue).CounterSamples
    $ceOps = 0; $ceBytes = 0
    try {
        $cc = (Get-Counter '\Process(hfsscomengine*)\IO Write Operations/sec',
                            '\Process(hfsscomengine*)\IO Write Bytes/sec' -ErrorAction Stop).CounterSamples
        $ceOps = ($cc | Where-Object { $_.Path -match 'Operations' } | Measure-Object CookedValue -Sum).Sum
        $ceBytes = ($cc | Where-Object { $_.Path -match 'Bytes' } | Measure-Object CookedValue -Sum).Sum
    } catch { }
    $rows += [pscustomobject]@{
        busy    = (Get-CounterValue $s 'Disk Time')
        wIOPS   = (Get-CounterValue $s 'Disk Writes/sec')
        wMBs    = (Get-CounterValue $s 'Write Bytes') / 1MB
        wLatMs  = (Get-CounterValue $s 'sec/Write') * 1000
        queue   = (Get-CounterValue $s 'Queue')
        pageW   = (Get-CounterValue $s 'Page Writes')
        availMB = (Get-CounterValue $s 'Available MBytes')
        ceIOPS  = $ceOps
        ceMBs   = $ceBytes / 1MB
    }
    Start-Sleep -Milliseconds 900
}

$avg = { param($p) [math]::Round((($rows | Measure-Object $p -Average).Average), 2) }
$max = { param($p) [math]::Round((($rows | Measure-Object $p -Maximum).Maximum), 2) }
$sum = { param($p) [math]::Round((($rows | Measure-Object $p -Sum).Sum), 0) }

Write-Host ""
Write-Host "===== Phase A: 系统计数器（$Seconds 秒）====="
Write-Host ("磁盘忙          平均 {0}%      峰值 {1}%" -f (& $avg 'busy'), (& $max 'busy'))
Write-Host ("写入速率        平均 {0} MB/s   峰值 {1} MB/s" -f (& $avg 'wMBs'), (& $max 'wMBs'))
Write-Host ("写 IOPS         平均 {0}      峰值 {1}" -f (& $avg 'wIOPS'), (& $max 'wIOPS'))
Write-Host ("平均写延迟      平均 {0} ms   峰值 {1} ms" -f (& $avg 'wLatMs'), (& $max 'wLatMs'))
Write-Host ("磁盘队列        平均 {0}      峰值 {1}" -f (& $avg 'queue'), (& $max 'queue'))
Write-Host ("页文件写        {0} 页（>0 说明内存/换页有份）" -f (& $sum 'pageW'))
Write-Host ("COMENGINE 写    平均 {0} MB/s   峰值 {1} MB/s / {2} IOPS" -f (& $avg 'ceMBs'), (& $max 'ceMBs'), (& $max 'ceIOPS'))

$avgWriteSize = if ((& $sum 'wIOPS') -gt 0) { [math]::Round(((& $sum 'wMBs') * 1MB) / (& $sum 'wIOPS'), 0) } else { 0 }
Write-Host ("平均写请求大小  {0} KB（越小越吃延迟，而不是带宽）" -f [math]::Round($avgWriteSize / 1KB, 1))

# ---------- Phase B: 合成小写 + flush ----------
Write-Host ""
Write-Host "===== Phase B: 合成小写+flush 测试（$SmallFiles 个 x $SmallKB KB）====="
New-Item -ItemType Directory -Force -Path $TestDir | Out-Null
$buf = New-Object byte[] ($SmallKB * 1024)
[System.Random]::new(42).NextBytes($buf)
$lat = New-Object System.Collections.Generic.List[double]
$sw = [System.Diagnostics.Stopwatch]::StartNew()
for ($i = 0; $i -lt $SmallFiles; $i++) {
    $path = Join-Path $TestDir ("w{0:D4}.bin" -f $i)
    $t = [System.Diagnostics.Stopwatch]::StartNew()
    $fs = [System.IO.FileStream]::new($path, [System.IO.FileMode]::Create, [System.IO.FileAccess]::Write,
                                      [System.IO.FileShare]::None, 4096, [System.IO.FileOptions]::WriteThrough)
    try { $fs.Write($buf, 0, $buf.Length); $fs.Flush($true) } finally { $fs.Dispose() }
    $t.Stop(); $lat.Add($t.Elapsed.TotalMilliseconds)
}
$sw.Stop()
$sorted = $lat | Sort-Object
function Pct($p) { $idx = [math]::Ceiling($p * $sorted.Count) - 1; if ($idx -lt 0) { $idx = 0 }; [math]::Round($sorted[$idx], 2) }
Write-Host ("p50 {0} ms   p95 {1} ms   p99 {2} ms   max {3} ms" -f (Pct 0.5), (Pct 0.95), (Pct 0.99), ([math]::Round($sorted[-1], 2)))
Write-Host ("总耗时 {0} ms，平均 {1} ms/文件（写路径: {2}）" -f [math]::Round($sw.Elapsed.TotalMilliseconds, 0), [math]::Round(($lat | Measure-Object -Average).Average, 2), $TestDir)
Remove-Item $TestDir -Recurse -Force -ErrorAction SilentlyContinue


