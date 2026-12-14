@echo off
rem Feed weibo-baidu links to Anan Tieba Workbench (127.0.0.1:8899).
rem Local side does NOT transfer anything - workbench does transfer/share/rewrite.
rem Watch mode: only links captured AFTER this script starts. Baseline resets on restart.
rem The actual spawn is done by tools\launch_tieba.py: cmd's "start ... >> log"
rem silently loses the child's output, and Start-Process breaks on this box because
rem HTTPS_PROXY and https_proxy collide in its environment dictionary.
chcp 65001 >nul
cd /d "%~dp0"
set "PY=C:\Users\Administrator\AppData\Local\Programs\Python\Python312\python.exe"
if not exist "%PY%" set "PY=C:\Users\Administrator\.workbuddy\binaries\python\versions\3.13.12\python.exe"
"%PY%" tools\launch_tieba.py %*
ping -n 3 127.0.0.1 >nul
