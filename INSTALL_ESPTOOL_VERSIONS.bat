@echo off
setlocal
cd /d "%~dp0Batch_Uploader_v1_10_9"
call INSTALL_ESPTOOL_VERSIONS.bat
exit /b %errorlevel%
