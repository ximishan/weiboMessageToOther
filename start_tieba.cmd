@echo off
rem Feed weibo-baidu links to Anan Tieba Workbench (127.0.0.1:8899).
rem Local side does NOT transfer anything - workbench does transfer/share/rewrite.
rem Watch mode: only links captured AFTER this script starts. Baseline resets on restart.
chcp 65001 >nul
cd /d "%~dp0"
start "" /min python -u tools\tieba_bridge.py --watch 300 --watch-max 5 --publish --yes --headless >> data\tieba_feed.log 2>&1
ping -n 3 127.0.0.1 >nul
echo Tieba feeder started. Log: data\tieba_feed.log
