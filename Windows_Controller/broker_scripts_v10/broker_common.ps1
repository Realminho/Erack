# E-Rack Windows MQTT local broker helpers. Windows PowerShell 5.1 compatible.
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

function Get-ERackMosquittoPath {
  $roots = @()
  $programFiles = [Environment]::GetEnvironmentVariable('ProgramFiles')
  $programFiles86 = [Environment]::GetEnvironmentVariable('ProgramFiles(x86)')
  $localAppData = [Environment]::GetEnvironmentVariable('LOCALAPPDATA')
  if ($programFiles) { $roots += (Join-Path $programFiles 'mosquitto\mosquitto.exe') }
  if ($programFiles86) { $roots += (Join-Path $programFiles86 'mosquitto\mosquitto.exe') }
  if ($localAppData) { $roots += (Join-Path $localAppData 'Programs\mosquitto\mosquitto.exe') }
  foreach ($p in $roots) { if ($p -and (Test-Path -LiteralPath $p -PathType Leaf)) { return $p } }
  $found = Get-Command 'mosquitto.exe' -ErrorAction SilentlyContinue
  if ($found) { return $found.Source }
  return $null
}

function Test-ERackTcpPort([string]$HostName='127.0.0.1',[int]$Port=11883) {
  $sock = New-Object System.Net.Sockets.TcpClient
  try {
    $pending = $sock.BeginConnect($HostName,$Port,$null,$null)
    if (-not $pending.AsyncWaitHandle.WaitOne(700)) { return $false }
    $sock.EndConnect($pending)
    return $true
  } catch { return $false }
  finally { $sock.Close() }
}

function Get-ERackBrokerDirectory {
  $p=Join-Path $env:LOCALAPPDATA 'ERack_WCS_Test'
  if (-not (Test-Path -LiteralPath $p)) { New-Item -ItemType Directory -Path $p -Force | Out-Null }
  return $p
}

function Get-ERackBrokerConfig {
  $p = Join-Path (Get-ERackBrokerDirectory) 'mosquitto_11883.conf'
  # Separate configuration: NEVER overwrite an existing mosquitto Windows service config.
  # Do not overwrite user's existing test config, even on repeated application startup.
  if (-not (Test-Path -LiteralPath $p)) {
    $body = @(
      '# E-Rack LOCAL TEST broker.  Anonymous MQTT: use trusted LAN ONLY.',
      'listener 11883 0.0.0.0',
      'allow_anonymous true',
      'persistence false',
      'log_type error',
      'log_type warning',
      'log_type notice'
    ) -join "`r`n"
    [System.IO.File]::WriteAllText($p,$body+"`r`n", (New-Object System.Text.UTF8Encoding($false)))
  }
  return $p
}

function Test-ERackMqttPub([string]$BrokerExe) {
  $client=Join-Path (Split-Path -Parent $BrokerExe) 'mosquitto_pub.exe'
  if (-not (Test-Path -LiteralPath $client)) { return $null }
  # A successful QoS1 publish requires a real MQTT broker handshake, not just an open TCP port.
  # Diagnostic topic is distinct from the specified E-Rack board protocol topics.
  & $client -h '127.0.0.1' -p 11883 -t 'erack/diagnostic/ping' -m '{}' -q 1 -i ('erack-local-probe-'+$PID) 2>$null
  return ($LASTEXITCODE -eq 0)
}
