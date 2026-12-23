param([ValidateRange(1,65535)][int]$Port=11883,[string]$BindHost='127.0.0.1',[switch]$Elevated,[switch]$ListenAll)
$ErrorActionPreference='Stop'
. (Join-Path $PSScriptRoot 'broker_common.ps1')
try {
  $BindHost=Get-ERackBindHost -BindHost $BindHost
  $admin=([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
  if (-not $admin) {
    Write-Host '[SETUP] Requesting administrator approval for Mosquitto installation / LAN firewall...'
    $args='-NoLogo -NoProfile -ExecutionPolicy Bypass -File "'+$PSCommandPath+'" -Port '+$Port+' -BindHost "'+$BindHost+'" -Elevated'
    if ($ListenAll) { $args += ' -ListenAll' }
    $child=Start-Process -FilePath 'powershell.exe' -ArgumentList $args -Verb RunAs -Wait -PassThru
    if ($child.ExitCode -ne 0) { throw ('Elevated setup exited with '+$child.ExitCode) }
    exit 0
  }
  $exe=Get-ERackMosquittoPath
  if (-not $exe) {
    $winget=Get-Command winget.exe -ErrorAction SilentlyContinue
    if (-not $winget) { throw 'winget not found; install Eclipse Mosquitto first or add mosquitto.exe to PATH.' }
    Write-Host '[SETUP] Installing Eclipse Mosquitto using winget...'
    & $winget.Source install -e --id EclipseFoundation.Mosquitto --source winget --accept-package-agreements --accept-source-agreements --silent
    $exe=Get-ERackMosquittoPath
    if (-not $exe) { throw ('Mosquitto install failed; winget code '+$LASTEXITCODE) }
  }
  $cfg=Get-ERackBrokerConfig -Port $Port -BindHost $BindHost -ListenAll:$ListenAll
  Write-Host ("[SETUP] Config $cfg")
  # Accessible from ESP32 on the same trusted private subnet, not all networks.
  $tag=Get-ERackBrokerTag -BindHost $BindHost -Port $Port -ListenAll:$ListenAll
  $rule="ERack WCS MQTT $tag Private LAN"
  $firewallLocal=if ($ListenAll -or $BindHost -eq '0.0.0.0') { 'Any' } else { $BindHost }
  if (($ListenAll -or $BindHost -ne '127.0.0.1') -and -not (Get-NetFirewallRule -DisplayName $rule -ErrorAction SilentlyContinue)) {
    New-NetFirewallRule -DisplayName $rule -Direction Inbound -Action Allow -Protocol TCP -LocalPort $Port -LocalAddress $firewallLocal -Profile Private -RemoteAddress LocalSubnet -Enabled True | Out-Null
  }
  Write-Host ("[OK] Mosquitto installed; Private LAN firewall rule port $Port ready.")
  exit 0
} catch {
  Write-Host ("[SETUP ERROR] $($_.Exception.Message)") -ForegroundColor Red
  exit 1
}
