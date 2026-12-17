# 00-Setup.ps1 - first-run configuration for a new worker host.
# Detects local IPv4 candidates and installed Ansys Electronics Desktop versions,
# then writes config\deployment.json. Run 01-Configure.ps1 afterwards.
#
# Examples:
#   .\00-Setup.ps1
#   .\00-Setup.ps1 -WorkerId hfss-lan-02 -LanIp 100.64.1.2 -BridgeIp 100.64.1.10
#   .\00-Setup.ps1 -WorkerId hfss-lan-02 -LanIp 192.168.1.20 -BridgeIp 192.168.1.10 -AedtVersion 252
param(
    [string]$WorkerId,
    [string]$LanIp,
    [string]$BridgeIp,
    [int]$HttpsPort = 8443,
    [int]$HttpPort = 8791,
    [string]$AedtVersion,
    [string]$AedtRoot,
    [string]$TaskPython = '',
    [int]$MaxConcurrentJobs = 1,
    [double]$MinFreeGb = 20,
    [double]$WarnFreeGb = 50,
    [double]$EmergencyFreeGb = 5,
    [double]$UnackedTtlHours = 48,
    [int]$MaxRecords = 2000,
    [string]$AedtTempDir = '',
    [switch]$NonInteractive,
    [switch]$Force
)

$ErrorActionPreference = 'Stop'
$root = $PSScriptRoot
$configPath = Join-Path $root 'config\deployment.json'
$examplePath = Join-Path $root 'config\deployment.example.json'

if ((Test-Path $configPath) -and -not $Force) {
    throw "config\deployment.json already exists. Use -Force to overwrite it (this keeps state but changes identity settings)."
}

function Test-IPv4([string]$value) {
    $address = $null
    if (-not [System.Net.IPAddress]::TryParse($value, [ref]$address)) { return $false }
    return ($address.AddressFamily -eq [System.Net.Sockets.AddressFamily]::InterNetwork)
}

function Get-LocalIPv4Candidates {
    $result = @()
    $nics = [System.Net.NetworkInformation.NetworkInterface]::GetAllNetworkInterfaces() |
        Where-Object { $_.OperationalStatus -eq 'Up' -and $_.NetworkInterfaceType -ne [System.Net.NetworkInformation.NetworkInterfaceType]::Loopback }
    foreach ($nic in $nics) {
        try { $props = $nic.GetIPProperties() } catch { continue }
        foreach ($unicast in $props.UnicastAddresses) {
            $ip = $unicast.Address.IPAddressToString
            if ($unicast.Address.AddressFamily -ne [System.Net.Sockets.AddressFamily]::InterNetwork) { continue }
            if ($ip -eq '127.0.0.1' -or $ip.StartsWith('169.254.')) { continue }
            $isTailscale = ($nic.Name -match 'Tailscale') -or ($ip -match '^100\.(6[4-9]|[7-9][0-9]|1[01][0-9]|12[0-7])\.')
            $result += [pscustomobject]@{ IP = $ip; Nic = $nic.Name; Tailscale = $isTailscale }
        }
    }
    return $result
}

function Get-AedtInstalls {
    $versions = @('252', '251', '242', '212', '202')
    $found = [ordered]@{}
    foreach ($version in $versions) {
        $roots = New-Object System.Collections.Generic.List[string]
        $envName = 'ANSYSEM_ROOT' + $version
        $envValue = [Environment]::GetEnvironmentVariable($envName)
        if ($envValue) { $roots.Add($envValue) }
        foreach ($drive in @('C:', 'D:', 'E:', 'F:')) {
            $roots.Add("$drive\Program Files\ANSYS Inc\v$version\AnsysEM")
            $roots.Add("$drive\Applications\ANSYS Inc\v$version\AnsysEM")
        }
        try {
            $clsidKey = "Registry::HKEY_CLASSES_ROOT\Ansoft.ElectronicsDesktop.$version\CLSID"
            if (Test-Path $clsidKey) {
                $clsid = (Get-ItemProperty -Path $clsidKey -Name '(default)' -ErrorAction Stop).'(default)'
                if ($clsid) {
                    $serverKey = "Registry::HKEY_CLASSES_ROOT\CLSID\$clsid\LocalServer32"
                    if (Test-Path $serverKey) {
                        $command = [string](Get-ItemProperty -Path $serverKey -Name '(default)' -ErrorAction SilentlyContinue).'(default)'
                        if ($command) {
                            $exe = $null
                            if ($command -match '^\s*"([^"]+?ansysedt\.exe)"') { $exe = $Matches[1] }
                            elseif ($command -match '^\s*(\S*?ansysedt\.exe)') { $exe = $Matches[1] }
                            if ($exe) { $roots.Add((Split-Path -Parent $exe)) }
                        }
                    }
                }
            }
        } catch { }
        foreach ($candidate in $roots) {
            if (-not $candidate) { continue }
            $exe = [System.IO.Path]::Combine($candidate, 'ansysedt.exe')
            if ((Test-Path -LiteralPath $exe) -and -not $found.Contains($version)) {
                $found[$version] = (Resolve-Path -LiteralPath $candidate).Path
            }
        }
    }
    return $found
}

$candidates = @(Get-LocalIPv4Candidates)
if (-not $LanIp) {
    if ($candidates.Count -eq 0) { throw 'No local IPv4 address found. Connect the network first.' }
    if ($NonInteractive) {
        $pick = $candidates | Where-Object { $_.Tailscale } | Select-Object -First 1
        if (-not $pick) { $pick = $candidates[0] }
        $LanIp = $pick.IP
        Write-Host ("Using local IPv4 {0} ({1})" -f $LanIp, $pick.Nic)
    } else {
        Write-Host 'Local IPv4 candidates:'
        for ($i = 0; $i -lt $candidates.Count; $i++) {
            $tag = if ($candidates[$i].Tailscale) { '  [Tailscale]' } else { '' }
            Write-Host ("  [{0}] {1}  ({2}){3}" -f ($i + 1), $candidates[$i].IP, $candidates[$i].Nic, $tag)
        }
        $choice = Read-Host ("Select the address this worker will be reached at [1-{0}] (default 1)" -f $candidates.Count)
        $index = 0
        if ($choice -and [int]::TryParse($choice, [ref]$index) -and $index -ge 1 -and $index -le $candidates.Count) { $index = $index - 1 }
        else { $index = 0 }
        $LanIp = $candidates[$index].IP
    }
}
if (-not (Test-IPv4 $LanIp)) { throw "LanIp is not a valid IPv4 address: $LanIp" }

while (-not $BridgeIp -or -not (Test-IPv4 $BridgeIp)) {
    if ($NonInteractive) { throw 'BridgeIp is required in non-interactive mode and must be a valid IPv4 address.' }
    $BridgeIp = Read-Host 'Bridge machine IPv4 address (the only source allowed by the firewall)'
}
if (-not $WorkerId) {
    if ($NonInteractive) { throw 'WorkerId is required in non-interactive mode.' }
    $defaultId = 'hfss-lan-' + ($env:COMPUTERNAME -replace '[^A-Za-z0-9._-]', '-')
    $WorkerId = Read-Host ("Worker id / node name (default {0})" -f $defaultId)
    if (-not $WorkerId) { $WorkerId = $defaultId }
}
if ($WorkerId -notmatch '^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$' -or $WorkerId -eq 'local') {
    throw 'WorkerId must be a unique node name (letters, digits, . _ -), not "local".'
}

$installs = Get-AedtInstalls
if (-not $installs.Contains($AedtVersion) -and -not $AedtRoot) {
    if ($AedtVersion) { throw "Requested AEDT version $AedtVersion is not installed. Found: $($installs.Keys -join ', ')" }
    if ($installs.Count -eq 0) {
        throw 'No Ansys Electronics Desktop installation found. Pass -AedtVersion/-AedtRoot explicitly, or install AEDT first.'
    }
    $AedtVersion = $installs.Keys[0]
    $AedtRoot = $installs[$AedtVersion]
    Write-Host ("Detected AEDT {0} at {1}" -f $AedtVersion, $AedtRoot)
} elseif ($AedtRoot) {
    if (-not (Test-Path -LiteralPath (Join-Path $AedtRoot 'ansysedt.exe'))) {
        throw "AedtRoot must be the directory that contains ansysedt.exe: $AedtRoot"
    }
    if (-not $AedtVersion) {
        if ($AedtRoot -match 'v(2\d\d)\b') { $AedtVersion = $Matches[1] }
        else { throw 'AedtVersion is required when AedtRoot is given (202/212/242/251/252).' }
    }
    $AedtRoot = (Resolve-Path -LiteralPath $AedtRoot).Path
}
if ($installs.Contains($AedtVersion) -and -not $AedtRoot) { $AedtRoot = $installs[$AedtVersion] }

if ($HttpsPort -lt 1024 -or $HttpsPort -gt 65535) { throw 'HttpsPort must be 1024-65535.' }
if ($HttpPort -lt 1024 -or $HttpPort -gt 65535) { throw 'HttpPort must be 1024-65535.' }
if ($HttpsPort -eq $HttpPort) { throw 'HttpsPort and HttpPort must differ.' }
if ($MaxConcurrentJobs -lt 1) { throw 'MaxConcurrentJobs must be at least 1.' }
if ($MinFreeGb -lt 0 -or $WarnFreeGb -lt 0 -or $EmergencyFreeGb -lt 0) { throw 'Disk thresholds must be non-negative.' }
if ($UnackedTtlHours -lt 0) { throw 'UnackedTtlHours must be non-negative.' }
if ($MaxRecords -lt 0) { throw 'MaxRecords must be non-negative.' }

$data = [ordered]@{
    worker_id           = $WorkerId
    lan_ip              = $LanIp
    bridge_ip           = $BridgeIp
    https_port          = $HttpsPort
    http_port           = $HttpPort
    aedt_version        = $AedtVersion
    aedt_root           = $AedtRoot
    task_python         = $TaskPython
    max_concurrent_jobs = $MaxConcurrentJobs
    min_free_gb         = $MinFreeGb
    warn_free_gb        = $WarnFreeGb
    emergency_free_gb   = $EmergencyFreeGb
    unacked_ttl_hours   = $UnackedTtlHours
    max_records         = $MaxRecords
    aedt_temp_dir       = $AedtTempDir
}

$json = $data | ConvertTo-Json
[System.IO.File]::WriteAllText($configPath, $json + "`r`n", (New-Object System.Text.UTF8Encoding($false)))

Write-Host ''
Write-Host 'Written config\deployment.json:'
Write-Host $json
Write-Host ''
Write-Host 'Next steps:'
Write-Host '  1) powershell -NoProfile -ExecutionPolicy Bypass -File .\Verify-Package.ps1'
Write-Host '  2) powershell -NoProfile -ExecutionPolicy Bypass -File .\01-Configure.ps1'
Write-Host '  3) (Administrator) powershell -NoProfile -ExecutionPolicy Bypass -File .\02-Enable-Firewall.ps1'
Write-Host '  4) powershell -NoProfile -ExecutionPolicy Bypass -File .\03-Start.ps1'
Write-Host '  5) powershell -NoProfile -ExecutionPolicy Bypass -File .\04-Test.ps1'
Write-Host '  6) powershell -NoProfile -ExecutionPolicy Bypass -File .\05-Export-Connection.ps1'
Write-Host '     Copy only the bridge-connection folder back to the bridge machine.'

