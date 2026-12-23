param([ValidateRange(1,65535)][int]$Port=11883,[string]$BindHost='127.0.0.1',[switch]$AutoInstall,[switch]$ListenAll)
$ErrorActionPreference='Stop'
. (Join-Path $PSScriptRoot 'broker_common.ps1')
try {
  $BindHost=Get-ERackBindHost -BindHost $BindHost
  $listenerHost=if ($ListenAll) { '0.0.0.0' } else { $BindHost }
  Write-Host ("[BROKER] Checking {0}:{1} (listener {2}:{1})" -f $BindHost,$Port,$listenerHost)
  $exe=Get-ERackMosquittoPath
  if (Test-ERackTcpPort -Port $Port -HostName $BindHost) {
    # v10 compatibility: its listener was 0.0.0.0:11883. Reuse an existing
    # working MQTT broker instead of failing merely because it listens on all NICs.
    # The exact-IP option still rejects a wildcard listener as requested.
    if (-not $ListenAll) {
      $listeners=@(Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue)
      $exact=@($listeners | Where-Object { $_.LocalAddress -eq $BindHost })
      $wildcard=@($listeners | Where-Object { $_.LocalAddress -eq '0.0.0.0' })
      if ($BindHost -ne '0.0.0.0' -and $BindHost -ne '127.0.0.1' -and $exact.Count -eq 0 -and $wildcard.Count -gt 0) {
        throw "Port $Port is already served by a wildcard listener. Enable v10 compatible mode or stop the old broker."
      }
    }
    $probe=Test-ERackMqttPub -BrokerExe $exe -Port $Port -HostName $BindHost
    if ($probe -eq $false) { throw "Port $Port is occupied, but MQTT QoS1 probe failed. Do not start a second broker." }
    Write-Host ("[BROKER] Existing MQTT listener reachable at {0}:{1}; reusing, no duplicate process." -f $BindHost,$Port)
    exit 0
  }
  if (-not $exe) {
    if (-not $AutoInstall) { throw 'Mosquitto not installed. Use INSTALL_MQTT_ONCE.bat.' }
    Write-Host '[BROKER] Mosquitto missing; one-time installation may request Windows administrator approval.'
    if ($ListenAll) {
      & powershell.exe -NoLogo -NoProfile -ExecutionPolicy Bypass -File (Join-Path $PSScriptRoot 'setup_mqtt_broker.ps1') -Port $Port -BindHost $BindHost -ListenAll
    } else {
      & powershell.exe -NoLogo -NoProfile -ExecutionPolicy Bypass -File (Join-Path $PSScriptRoot 'setup_mqtt_broker.ps1') -Port $Port -BindHost $BindHost
    }
    if ($LASTEXITCODE -ne 0) { throw 'One-time Mosquitto installation/configuration failed or was cancelled.' }
    $exe=Get-ERackMosquittoPath
    if (-not $exe) { throw 'Mosquitto binary not found after installation.' }
  }
  # If Mosquitto already exists but no private-LAN firewall rule exists,
  # first use also provisions the LAN rule (may request one Windows UAC approval).
  if ($AutoInstall -and ($ListenAll -or $BindHost -ne '127.0.0.1')) {
    $tag=Get-ERackBrokerTag -BindHost $BindHost -Port $Port -ListenAll:$ListenAll
    $rule = "ERack WCS MQTT $tag Private LAN"
    $foundRule = Get-NetFirewallRule -DisplayName $rule -ErrorAction SilentlyContinue
    if (-not $foundRule) {
      Write-Host '[BROKER] Checking Private LAN firewall permission (UAC may appear)...'
      & powershell.exe -NoLogo -NoProfile -ExecutionPolicy Bypass -File (Join-Path $PSScriptRoot 'setup_mqtt_broker.ps1') -Port $Port -BindHost $BindHost -ListenAll:$ListenAll
      if ($LASTEXITCODE -ne 0) {
        Write-Host '[BROKER WARN] Local broker can start, but ESP32 access may be blocked by Windows Firewall. Run INSTALL_MQTT_ONCE.bat.'
      }
    }
  }
  $cfg=Get-ERackBrokerConfig -Port $Port -BindHost $BindHost -ListenAll:$ListenAll
  $dir=Get-ERackStateDir
  $logdir=Join-Path $dir 'logs'
  if (-not (Test-Path -LiteralPath $logdir)) { New-Item -ItemType Directory -Path $logdir -Force | Out-Null }
  # Unique logs avoid locks held by long-lived child processes on Windows.
  $tag = '{0}_{1}_{2}' -f (Get-ERackBrokerTag -BindHost $BindHost -Port $Port -ListenAll:$ListenAll),$PID,[DateTime]::UtcNow.Ticks
  $out=Join-Path $logdir ("mosquitto_$tag.stdout.log")
  $err=Join-Path $logdir ("mosquitto_$tag.stderr.log")
  Write-Host ("[BROKER] Launching $exe with listener ${listenerHost}:$Port; client connects to ${BindHost}:$Port")
  $proc=Start-Process -FilePath $exe -ArgumentList @('-c',('"'+$cfg+'"'),'-v') -WindowStyle Minimized -PassThru -RedirectStandardOutput $out -RedirectStandardError $err
  $ident=Get-ERackBrokerTag -BindHost $BindHost -Port $Port -ListenAll:$ListenAll
  $pidpath=Join-Path $dir ("broker_$ident.pid")
  [System.IO.File]::WriteAllText($pidpath,[string]$proc.Id)
  $ready=$false
  for($i=0;$i -lt 24;$i++) {
    Start-Sleep -Milliseconds 250
    if (Test-ERackTcpPort -Port $Port -HostName $BindHost) { $ready=$true; break }
    if ($proc.HasExited) { break }
  }
  if (-not $ready) { throw ("Broker did not bind ${BindHost}:$Port; see $err") }
  $probe=Test-ERackMqttPub -BrokerExe $exe -Port $Port -HostName $BindHost
  if ($probe -eq $false) { throw "Broker listening, but MQTT probe failed. See $err" }
  Write-Host ("[OK] MQTT reachable at ${BindHost}:$Port (listener ${listenerHost}:$Port; PID=$($proc.Id)).")
  exit 0
} catch {
  Write-Host ("[BROKER ERROR] $($_.Exception.Message)") -ForegroundColor Red
  exit 1
}
