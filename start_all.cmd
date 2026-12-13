@echo off
rem 一键起管理页 + 轮询，零窗口（pythonw + WMI，父进程 WmiPrvSE，不受本窗口生命周期影响）。
rem 已经在跑的不会重复起；要停用 stop_all.cmd。
chcp 65001 >nul
cd /d "%~dp0"
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0tools\start_bg.ps1" -Target both
echo.
echo   管理页  http://127.0.0.1:8791
echo   轮询    dry_run 由 config.runtime.dry_run 决定
echo.
timeout /t 4 >nul
