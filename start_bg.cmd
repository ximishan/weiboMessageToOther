@echo off
rem 后台启动（不弹黑窗口），并且脱离本窗口的 Job：关掉这个窗口服务仍然活着。
rem 已经在跑的不会重复起。要停止见 stop_all.cmd。
chcp 65001 >nul
cd /d "%~dp0"
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0tools\start_bg.ps1" -Target both
echo.
timeout /t 6 >nul
