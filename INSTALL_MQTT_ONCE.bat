@echo off
setlocal
cd /d "%~dp0"
set "ERACK_BIND_IP=%~1"
if not defined ERACK_BIND_IP set "ERACK_BIND_IP=127.0.0.1"
set "ERACK_BIND_PORT=%~2"
if not defined ERACK_BIND_PORT set "ERACK_BIND_PORT=11883"
echo [BROKER] Setup for %ERACK_BIND_IP%:%ERACK_BIND_PORT% using v10-compatible LAN listener
powershell.exe -NoLogo -NoProfile -ExecutionPolicy Bypass -File "%~dp0Windows_Controller\broker_scripts\setup_mqtt_broker.ps1" -Port %ERACK_BIND_PORT% -BindHost %ERACK_BIND_IP% -ListenAll
if errorlevel 1 (echo [ERROR] Setup failed.) else (echo [OK] Setup complete.)
pause
