@echo off
rem Start only the watcher, no window. Polls every config.runtime.poll_interval seconds.
rem Skipped if already running - two watchers would crawl and transfer twice.
chcp 65001 >nul
cd /d "%~dp0"
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0tools\start_bg.ps1" -Target watch
ping -n 4 127.0.0.1 >nul
