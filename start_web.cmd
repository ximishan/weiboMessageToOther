@echo off
rem 只起管理页，零窗口。双击后本窗口 3 秒自动关闭，服务继续在后台跑。
rem 已经在跑就跳过，不会起第二份（两个 web 抢 8791 会有一个失败）。
chcp 65001 >nul
cd /d "%~dp0"
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0tools\start_bg.ps1" -Target web
timeout /t 3 >nul
