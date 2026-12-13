@echo off
rem 只起轮询，零窗口。每 config.runtime.poll_interval 秒抓一轮。
rem 已经在跑就跳过 —— 两个 watch 会重复抓取、重复转存、重复发帖。
chcp 65001 >nul
cd /d "%~dp0"
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0tools\start_bg.ps1" -Target watch
timeout /t 3 >nul
