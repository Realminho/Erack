param([switch]$Elevated)
$ErrorActionPreference='Stop'
. (Join-Path $PSScriptRoot 'broker_common.ps1')
try {
  $isAdmin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
  if (-not $isAdmin) {
    Write-Host '[SETUP] Windows approval is required once for installation / Private firewall rule.'
    $params='-NoProfile -ExecutionPolicy Bypass -File "'+$PSCommandPath+'" -Elevated'
    try {
      $p = Start-Process -FilePath 'powershell.exe' -ArgumentList $params -Verb RunAs -Wait -PassThru
      if ($p.ExitCode -ne 0) { throw ('Elevated setup failed (exit '+$p.ExitCode+').') }
      Write-Host '[OK] One-time setup completed.'
      exit 0
    } catch { Write-Host ('[ERROR] UAC approval cancelled or elevated setup failed: '+$_); exit 1 }
  }

  Write-Host '[1/3] Checking Mosquitto installation...'
  $exe=Get-ERackMosquittoPath
  if (-not $exe) {
    $winget=Get-Command 'winget.exe' -ErrorAction SilentlyContinue
    if (-not $winget) {
      throw 'winget not available. Install Microsoft App Installer, or install Mosquitto from https://mosquitto.org/download/, then run this BAT again.'
    }
    Write-Host '[SETUP] Installing Mosquitto using Windows Package Manager (winget)...'
    & $winget.Source install -e --id EclipseFoundation.Mosquitto --source winget --silent --accept-package-agreements --accept-source-agreements
    $rc=$LASTEXITCODE
    $exe=Get-ERackMosquittoPath
    if (-not $exe) { throw ('Mosquitto installer failed or executable not found; winget exit code '+$rc) }
  }
  Write-Host ('[OK] Mosquitto: '+$exe)
  Write-Host '[2/3] Saving dedicated E-Rack 11883 broker config...'
  $cfg=Get-ERackBrokerConfig
  Write-Host ('[OK] Broker config: '+$cfg)
  Write-Host '[3/3] Opening TCP 11883 for trusted Private LAN (LocalSubnet only)...'
  $ruleName='ERack WCS Local MQTT 11883 Private LAN'
  $old=Get-NetFirewallRule -DisplayName $ruleName -ErrorAction SilentlyContinue
  if (-not $old) {
    New-NetFirewallRule -DisplayName $ruleName -Direction Inbound -Action Allow -Protocol TCP -LocalPort 11883 -Profile Private -RemoteAddress LocalSubnet -Enabled True | Out-Null
  }
  Write-Host '[OK] Private profile, local subnet only. Do not expose port 11883 to the Internet.'
  Write-Host '[OK] Mosquitto setup complete. Controller launcher will start broker automatically.'
  exit 0
} catch {
  Write-Host ('[ERROR] '+$_) -ForegroundColor Red
  exit 1
}
