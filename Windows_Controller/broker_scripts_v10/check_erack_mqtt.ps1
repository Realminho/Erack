param([string]$Target='127.0.0.1',[int]$Port=11883)
$ErrorActionPreference='Continue'
. (Join-Path $PSScriptRoot 'broker_common.ps1')
Write-Host '=== E-Rack WCS MQTT connectivity check ==='
Write-Host ('PC name: '+$env:COMPUTERNAME)
Write-Host ('Target: '+$Target+':'+$Port)
Write-Host '[IP] Windows LAN addresses:'
Get-NetIPAddress -AddressFamily IPv4 -ErrorAction SilentlyContinue |
  Where-Object { $_.IPAddress -notlike '169.254.*' -and $_.IPAddress -ne '127.0.0.1' } |
  ForEach-Object { Write-Host (' - '+$_.IPAddress+' ('+$_.InterfaceAlias+')') }
Write-Host '[TCP] Checking socket...'
if (Test-ERackTcpPort -HostName $Target -Port $Port) {
  Write-Host ('[PASS] TCP accessible: '+$Target+':'+$Port)
} else {
  Write-Host ('[FAIL] TCP not reachable on '+$Target+':'+$Port)
  Write-Host 'Check Mosquitto process/config, computer IPv4, Wi-Fi network, and Private firewall profile.'
  exit 1
}
$exe=Get-ERackMosquittoPath
if ($exe -and $Target -eq '127.0.0.1' -and $Port -eq 11883) {
  $result=Test-ERackMqttPub $exe
  if ($result -eq $true) { Write-Host '[PASS] MQTT QoS1 publish and broker handshake.' }
  elseif ($result -eq $false) { Write-Host '[FAIL] TCP open but MQTT QoS1 connect/publish failed.';exit 2 }
  else { Write-Host '[INFO] mosquitto_pub.exe missing; MQTT protocol test skipped.' }
} else { Write-Host '[INFO] TCP verified; MQTT application handshake must be tested with Windows Controller CONNECT.' }
Write-Host '[NEXT] Windows Controller CONNECT, Pi TEST S1/S2 ON, inspect RX sensor and TX display.'
exit 0
