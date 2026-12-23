@echo off
setlocal
cd /d "%~dp0"
set "PY_CMD=py -3"
where py >nul 2>nul || set "PY_CMD=python"
for /f "usebackq tokens=1,2,3" %%A in (`%PY_CMD% -c "import json; d=json.load(open('Windows_Controller/wcs_multi_settings.json',encoding='utf-8')); print(d.get('broker','127.0.0.1'),d.get('port',11883),'all' if d.get('broker_v10_compatible',True) else 'exact')"`) do (
  set "ERACK_IP=%%A"
  set "ERACK_PORT=%%B"
  set "ERACK_MODE=%%C"
)
if not defined ERACK_IP (echo [ERROR] Controller settings unavailable & pause & exit /b 1)
set "ERACK_OPTION="
if /i "%ERACK_MODE%"=="all" set "ERACK_OPTION=-ListenAll"
echo [BROKER] %ERACK_IP%:%ERACK_PORT% ^(mode: %ERACK_MODE%^)
if /i "%ERACK_MODE%:%ERACK_PORT%"=="all:11883" (
  powershell.exe -NoLogo -NoProfile -ExecutionPolicy Bypass -File "%~dp0Windows_Controller\broker_scripts_v10\stop_v10_owned_broker.ps1"
) else (
  powershell.exe -NoLogo -NoProfile -ExecutionPolicy Bypass -File "%~dp0Windows_Controller\broker_scripts\stop_erack_broker.ps1" -BindHost %ERACK_IP% -Port %ERACK_PORT% %ERACK_OPTION%
)
if errorlevel 1 (echo [ERROR] Broker operation failed.) else (echo [OK] Broker operation completed.)
pause
