@echo off
rem Play: join whoever is hosting, or host yourself. In Minecraft, join "localhost".
title MCSync
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0start.ps1" %*
echo.
pause
