Get-NetIPAddress -AddressFamily IPv4 -ErrorAction Stop |
    Where-Object { $_.IPAddress -ne '127.0.0.1' -and $_.IPAddress -notlike '169.254.*' } |
    Select-Object InterfaceAlias,IPAddress,PrefixLength,AddressState | Format-Table -AutoSize
Get-NetConnectionProfile | Select-Object InterfaceAlias,Name,NetworkCategory | Format-Table -AutoSize
