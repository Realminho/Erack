@echo off
setlocal
cd /d "%~dp0"
py -3 -c "import paho.mqtt.client" >nul 2>&1
if errorlevel 1 (
  echo Installing paho-mqtt...
  py -3 -m pip install -r requirements.txt
  if errorlevel 1 (
    echo ERROR: Python 3 / pip / paho-mqtt are required.
    pause
    exit /b 1
  )
)
py -3 wcs_monitor_only.py
if errorlevel 1 pause
