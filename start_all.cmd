@echo off
rem Start both web UI and watcher, detached, with no console window.
rem Already-running instances are skipped. Use stop_all.cmd to stop.
chcp 65001 >nul
cd /d "%~dp0"
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0tools\start_bg.ps1" -Target both
echo.
echo   Web UI : http://127.0.0.1:8791
echo   Watch  : interval = config.runtime.poll_interval
echo.
ping -n 5 127.0.0.1 >nul
