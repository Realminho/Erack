# Boot exactly as original v10 START_ALL.bat, but only if local/v10/11883 is enabled.
$ErrorActionPreference='Stop'
try {
  $cfg=Join-Path (Split-Path -Parent $PSScriptRoot) 'wcs_multi_settings.json'
  if (-not (Test-Path -LiteralPath $cfg)) { Write-Host '[BROKER] Settings not found; GUI handles broker startup.'; exit 0 }
  $data=Get-Content -LiteralPath $cfg -Raw -Encoding UTF8 | ConvertFrom-Json
  if ($data.local_broker_enabled -and $data.broker_v10_compatible -and [int]$data.port -eq 11883) {
    Write-Host '[BROKER] Original v10 startup: 127.0.0.1:11883 / 0.0.0.0 listener'
    # Just like original v10 START_ALL.bat: run the original .ps1, no output redirection.
    & powershell.exe -NoLogo -NoProfile -ExecutionPolicy Bypass -File (Join-Path $PSScriptRoot 'ensure_erack_broker.ps1') -AutoInstall
    if ($LASTEXITCODE -ne 0) { Write-Host '[WARN] v10 broker startup failed; GUI will display the reason.'; exit 2 }
    exit 0
  }
  Write-Host '[BROKER] Non-v10 or external/custom endpoint: GUI will manage the broker.'
  exit 0
} catch { Write-Host ("[WARN] Cannot perform v10 preflight: $($_.Exception.Message)"); exit 2 }
