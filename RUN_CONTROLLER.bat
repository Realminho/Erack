@echo off
setlocal
cd /d "%~dp0Windows_Controller"
where py >nul 2>nul
if errorlevel 1 (set "PY=python") else (set "PY=py -3")
%PY% -c "import paho.mqtt.client" >nul 2>nul
if errorlevel 1 (
  %PY% -m pip install "paho-mqtt>=1.6,<3"
  if errorlevel 1 (echo paho-mqtt installation failed & pause & exit /b 1)
)
%PY% -c "import openpyxl" >nul 2>nul
if errorlevel 1 (
  %PY% -m pip install "openpyxl>=3.1,<4"
  if errorlevel 1 echo [WARNING] openpyxl installation failed. Excel export unavailable.
)
%PY% -c "import cryptography" >nul 2>nul
if errorlevel 1 (
  %PY% -m pip install "cryptography>=41,<48"
  if errorlevel 1 echo [WARNING] cryptography installation failed. Local HTTPS OTA unavailable.
)
REM GUI checks requested MQTT endpoint before starting any locally owned broker.
echo [BROKER] Controller will validate the configured endpoint before local startup.
%PY% wcs_multi_controller.py
if errorlevel 1 pause
