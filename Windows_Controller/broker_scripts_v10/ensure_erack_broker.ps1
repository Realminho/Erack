param([switch]$AutoInstall)
$ErrorActionPreference='Stop'
. (Join-Path $PSScriptRoot 'broker_common.ps1')
try {
  Write-Host '[BROKER] Checking local TCP 11883...'
  $exe=Get-ERackMosquittoPath
  if ((Test-ERackTcpPort) -and $exe) {
    $pub=Test-ERackMqttPub $exe
    if ($pub -eq $false) { throw 'TCP 11883 is open, but MQTT QoS1 handshake failed. Possible port conflict or incompatible broker.' }
    Write-Host '[BROKER] Already listening. Reusing existing broker; no second process launched.'
    exit 0
  }
  if (Test-ERackTcpPort) {
    Write-Host '[BROKER] TCP 11883 already open (broker executable not found); not launching a second instance.'
    exit 0
  }
  if (-not $exe) {
    if (-not $AutoInstall) { throw 'Mosquitto missing. Run INSTALL_MQTT_ONCE.bat first.' }
    Write-Host '[BROKER] Not installed. Starting one-time setup (Windows UAC may appear)...'
    & 'powershell.exe' -NoLogo -NoProfile -ExecutionPolicy Bypass -File (Join-Path $PSScriptRoot 'setup_mqtt_broker.ps1')
    if ($LASTEXITCODE -ne 0) { throw 'One-time Mosquitto setup was not completed.' }
    $exe=Get-ERackMosquittoPath
    if (-not $exe) { throw 'Mosquitto executable still not found after installation.' }
  }
  $cfg=Get-ERackBrokerConfig
  $logs=Join-Path (Get-ERackBrokerDirectory) 'logs'
  if (-not (Test-Path $logs)) { New-Item -ItemType Directory -Path $logs -Force | Out-Null }
  $outLog=Join-Path $logs 'mosquitto_stdout_latest.log'
  $errLog=Join-Path $logs 'mosquitto_stderr_latest.log'
  Write-Host ('[BROKER] Starting: '+$exe+' -c '+$cfg)
  # Separate foreground test broker; do not modify/start/stop Windows Mosquitto service.
  $p=Start-Process -FilePath $exe -ArgumentList @('-c',('"'+$cfg+'"'),'-v') -WindowStyle Minimized -PassThru -RedirectStandardOutput $outLog -RedirectStandardError $errLog
  $pidFile=Join-Path (Get-ERackBrokerDirectory) 'erack_started_broker.pid'
  [System.IO.File]::WriteAllText($pidFile,[string]$p.Id)
  $ready=$false
  for($i=0;$i -lt 15;$i++) {
    Start-Sleep -Milliseconds 250
    if (Test-ERackTcpPort) { $ready=$true; break }
    if ($p.HasExited) { break }
  }
  if (-not $ready) { throw ('Broker failed to listen on 11883. See '+$errLog+' / '+$outLog) }
  $pub=Test-ERackMqttPub $exe
  if ($pub -eq $false) { throw 'Port opened but MQTT protocol test failed. Check broker log.' }
  Write-Host ('[OK] MQTT local broker ready at 127.0.0.1:11883; pid='+$p.Id)
  exit 0
} catch { Write-Host ('[BROKER ERROR] '+$_) -ForegroundColor Red; exit 1 }
