@echo off
rem Start only the web UI, no window. This window closes itself after 3 seconds.
rem Skipped if already running - a second web would fail on port 8791.
chcp 65001 >nul
cd /d "%~dp0"
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0tools\start_bg.ps1" -Target web
echo   Web UI : http://127.0.0.1:8791
ping -n 4 127.0.0.1 >nul
