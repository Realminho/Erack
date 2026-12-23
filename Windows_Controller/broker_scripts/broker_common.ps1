# E-Rack v14 local Mosquitto helper (Windows PowerShell 5.1+)
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

function Get-ERackMosquittoPath {
  $candidates = @()
  if ($env:ProgramFiles) { $candidates += (Join-Path $env:ProgramFiles 'mosquitto\mosquitto.exe') }
  $programFilesX86 = [Environment]::GetEnvironmentVariable('ProgramFiles(x86)')
  if ($programFilesX86) { $candidates += (Join-Path $programFilesX86 'mosquitto\mosquitto.exe') }
  if ($env:LOCALAPPDATA) { $candidates += (Join-Path $env:LOCALAPPDATA 'Programs\mosquitto\mosquitto.exe') }
  foreach ($path in $candidates) { if (Test-Path -LiteralPath $path -PathType Leaf) { return $path } }
  $cmd=Get-Command mosquitto.exe -ErrorAction SilentlyContinue
  if ($cmd) { return $cmd.Source }
  return $null
}

function Get-ERackStateDir {
  $root = Join-Path $env:LOCALAPPDATA 'ERack_WCS_Test'
  if (-not (Test-Path -LiteralPath $root)) { New-Item -ItemType Directory -Path $root -Force | Out-Null }
  return $root
}

function Get-ERackBindHost([string]$BindHost) {
  if ($BindHost -ieq 'localhost' -or $BindHost -eq '::1' -or $BindHost -eq '[::1]') { return '127.0.0.1' }
  $ip=[System.Net.IPAddress]::None
  if (-not [System.Net.IPAddress]::TryParse($BindHost, [ref]$ip) -or
      $ip.AddressFamily -ne [System.Net.Sockets.AddressFamily]::InterNetwork) {
    throw 'Local Broker bind host must be an IPv4 address (e.g. 192.168.2.189).'
  }
  $normalized=$ip.ToString()
  if ($normalized -ne '127.0.0.1' -and $normalized -ne '0.0.0.0') {
    $owned=Get-NetIPAddress -AddressFamily IPv4 -IPAddress $normalized -ErrorAction SilentlyContinue
    if (-not $owned) { throw "IP $normalized is not assigned to this Windows PC. Configure the LAN adapter first." }
  }
  return $normalized
}

function Get-ERackBrokerTag([string]$BindHost, [int]$Port, [switch]$ListenAll) {
  if ($ListenAll) { return ("{0}_all" -f $Port) }
  $normalized=Get-ERackBindHost -BindHost $BindHost
  return ('{0}_{1}' -f $Port, ($normalized -replace '[^0-9a-zA-Z]', '_'))
}

function Get-ERackBrokerConfig([int]$Port=11883,[string]$BindHost='127.0.0.1',[switch]$ListenAll) {
  $normalized=Get-ERackBindHost -BindHost $BindHost
  $listenerHost=if ($ListenAll) { '0.0.0.0' } else { $normalized }
  $tag=Get-ERackBrokerTag -BindHost $normalized -Port $Port -ListenAll:$ListenAll
  $config=Join-Path (Get-ERackStateDir) ("mosquitto_{0}.conf" -f $tag)
  # Separate config per listener mode/port; never rewrite Mosquitto's Windows service config.
  $lines=@(
    '# E-Rack test broker for a trusted private LAN only.',
    ("listener {0} {1}" -f $Port,$listenerHost),
    'allow_anonymous true',
    'persistence false',
    'log_type error',
    'log_type warning',
    'log_type notice'
  )
  [System.IO.File]::WriteAllText($config, (($lines -join "`r`n") + "`r`n"), (New-Object System.Text.UTF8Encoding($false)))
  return $config
}

function Test-ERackTcpPort([int]$Port=11883,[string]$HostName='127.0.0.1') {
  $target=Get-ERackBindHost -BindHost $HostName
  if ($target -eq '0.0.0.0') { $target='127.0.0.1' }
  $sock=New-Object System.Net.Sockets.TcpClient
  try {
    $attempt=$sock.BeginConnect($target,$Port,$null,$null)
    if (-not $attempt.AsyncWaitHandle.WaitOne(750)) { return $false }
    $sock.EndConnect($attempt)
    return $true
  } catch { return $false } finally { $sock.Close() }
}

function Test-ERackMqttPub([string]$BrokerExe,[int]$Port=11883,[string]$HostName='127.0.0.1') {
  if (-not $BrokerExe) { return $null }
  $target=Get-ERackBindHost -BindHost $HostName
  if ($target -eq '0.0.0.0') { $target='127.0.0.1' }
  $pub=Join-Path (Split-Path -Parent $BrokerExe) 'mosquitto_pub.exe'
  if (-not (Test-Path -LiteralPath $pub)) { return $null }
  & $pub -h $target -p $Port -t 'erack/diagnostic/ping' -m '{}' -q 1 -W 3 -i ('erack-probe-'+$PID) 2>$null
  return ($LASTEXITCODE -eq 0)
}
