@echo off
setlocal
cd /d "%~dp0"
echo [1/2] Checking required Python packages...
py -3 -m pip install -r requirements.txt
if errorlevel 1 goto :failed
echo [2/2] Starting E-Rack Batch Uploader...
py -3 erack_batch_uploader.py
if errorlevel 1 goto :failed
exit /b 0
:failed
echo.
echo Launcher failed. Please check the error message above.
pause
exit /b 1
