@echo off
rem Start in background with no black window; survives closing this window.
rem Already-running instances are skipped. Use stop_all.cmd to stop.
chcp 65001 >nul
cd /d "%~dp0"
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0tools\start_bg.ps1" -Target both
echo.
ping -n 7 127.0.0.1 >nul
