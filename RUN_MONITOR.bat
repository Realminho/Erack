@echo off
setlocal
cd /d "%~dp0Windows_Monitor"
where py >nul 2>nul
if errorlevel 1 (set "PY=python") else (set "PY=py -3")
%PY% -c "import paho.mqtt.client" >nul 2>nul
if errorlevel 1 (
  %PY% -m pip install "paho-mqtt>=1.6,<3"
  if errorlevel 1 (echo paho-mqtt installation failed & pause & exit /b 1)
)
%PY% wcs_monitor_only.py
if errorlevel 1 pause
