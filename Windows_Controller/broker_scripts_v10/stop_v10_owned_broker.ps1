# Companion STOP for the original v10 broker starter. Never terminate a service.
$ErrorActionPreference='Stop'
. (Join-Path $PSScriptRoot 'broker_common.ps1')
try {
  $pidFile=Join-Path (Get-ERackBrokerDirectory) 'erack_started_broker.pid'
  if (-not (Test-Path -LiteralPath $pidFile)) { throw 'Original v10 broker PID not found; existing broker was not started by E-Rack. No process stopped.' }
  $brokerPid=0
  $pidText=([System.IO.File]::ReadAllText($pidFile)).Trim()
  if (-not [int]::TryParse($pidText,[ref]$brokerPid) -or $brokerPid -le 0) { throw 'Invalid original broker PID file.' }
  $proc=Get-CimInstance Win32_Process -Filter ("ProcessId=$brokerPid") -ErrorAction SilentlyContinue
  if (-not $proc) { Remove-Item -LiteralPath $pidFile -Force; Write-Host '[INFO] v10 broker is already stopped.'; exit 0 }
  if ($proc.Name -ine 'mosquitto.exe' -or -not $proc.CommandLine -or -not $proc.CommandLine.Contains('mosquitto_11883.conf')) {
    throw 'PID does not belong to the original v10 E-Rack broker; no process terminated.'
  }
  Stop-Process -Id $brokerPid -ErrorAction Stop
  Remove-Item -LiteralPath $pidFile -Force
  Write-Host ("[OK] Original v10 broker stopped (PID=$brokerPid).")
  exit 0
} catch { Write-Host ("[STOP] $($_.Exception.Message)") -ForegroundColor Yellow; exit 1 }
