@echo off
rem First-time setup: installs what is missing and asks for your invite code.
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0setup.ps1" %*
echo.
pause
