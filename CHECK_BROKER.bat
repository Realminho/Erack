@echo off
setlocal
cd /d "%~dp0"
set "PY_CMD=py -3"
where py >nul 2>nul || set "PY_CMD=python"
for /f "usebackq tokens=1,2" %%A in (`%PY_CMD% -c "import json; d=json.load(open('Windows_Controller/wcs_multi_settings.json',encoding='utf-8')); print(d.get('broker','192.168.2.189'),d.get('port',11883))"`) do (
  set "ERACK_IP=%%A"
  set "ERACK_PORT=%%B"
)
if not defined ERACK_IP (echo [ERROR] Read Controller settings failed & pause & exit /b 1)
echo [MQTT] Testing %ERACK_IP%:%ERACK_PORT% ...
powershell.exe -NoLogo -NoProfile -ExecutionPolicy Bypass -File "%~dp0Windows_Controller\broker_scripts\check_erack_mqtt.ps1" -Target %ERACK_IP% -Port %ERACK_PORT%
if errorlevel 1 (echo [ERROR] MQTT check failed.) else (echo [OK] MQTT check complete.)
pause
