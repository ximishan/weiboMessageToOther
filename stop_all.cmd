@echo off
rem Stop the background web UI and watcher.
chcp 65001 >nul
cd /d "%~dp0"
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0tools\stop_bg.ps1"
echo.
ping -n 9 127.0.0.1 >nul
