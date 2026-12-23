param([ValidateRange(1,65535)][int]$Port=11883,[string]$BindHost='127.0.0.1',[switch]$ListenAll)
$ErrorActionPreference='Stop'
. (Join-Path $PSScriptRoot 'broker_common.ps1')
try {
  $BindHost=Get-ERackBindHost -BindHost $BindHost
  $ident=Get-ERackBrokerTag -BindHost $BindHost -Port $Port -ListenAll:$ListenAll
  $pidfile=Join-Path (Get-ERackStateDir) ("broker_$ident.pid")
  # Stop ONLY an E-Rack v17 instance that was started under this listener mode.
  # Old v10 processes and Windows services are reused but never killed implicitly.
  $expected=("mosquitto_$ident.conf")
  if (-not (Test-Path -LiteralPath $pidfile)) { throw 'No E-Rack-managed broker at this IP:port. A Windows service or other instance will not be stopped.' }
  $pidText=([System.IO.File]::ReadAllText($pidfile)).Trim()
  $brokerPid=0
  if (-not [int]::TryParse($pidText,[ref]$brokerPid)) { throw 'Invalid E-Rack broker PID file.' }
  $process=Get-CimInstance Win32_Process -Filter ("ProcessId=$brokerPid") -ErrorAction SilentlyContinue
  if (-not $process) { Remove-Item -LiteralPath $pidfile -Force; Write-Host '[INFO] E-Rack broker already stopped.'; exit 0 }
  if ($process.Name -ine 'mosquitto.exe' -or -not $process.CommandLine -or -not $process.CommandLine.Contains($expected)) {
    throw 'PID belongs to an unmanaged process or different broker. No process terminated.'
  }
  Stop-Process -Id $brokerPid -ErrorAction Stop
  Remove-Item -LiteralPath $pidfile -Force
  Write-Host ("[OK] Stopped E-Rack-managed broker for ${BindHost}:$Port (PID=$brokerPid).")
  exit 0
} catch { Write-Host ("[ERROR] $($_.Exception.Message)") -ForegroundColor Red; exit 1 }
