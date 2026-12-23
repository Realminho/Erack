@echo off
setlocal
cd /d "%~dp0"
for %%V in (5.6.0 5.1.0) do (
  echo Installing isolated esptool %%V ...
  py -3 -m venv ".esptool_versions\%%V"
  if errorlevel 1 goto failed
  ".esptool_versions\%%V\Scripts\python.exe" -m pip install "esptool==%%V"
  if errorlevel 1 goto failed
  ".esptool_versions\%%V\Scripts\python.exe" -m esptool version
  if errorlevel 1 goto failed
)
echo Done. Restart Batch Uploader and select the installed version.
pause
exit /b 0
:failed
echo Installation failed. Check Internet access and Python compatibility.
pause
exit /b 1
