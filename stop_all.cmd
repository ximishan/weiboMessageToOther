@echo off
rem 停掉后台的 web + watch
chcp 65001 >nul
cd /d "%~dp0"
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0tools\stop_bg.ps1"
echo.
timeout /t 8 >nul
