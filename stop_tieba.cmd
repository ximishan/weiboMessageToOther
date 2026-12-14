@echo off
rem Stop the tieba feeder. Reads data\tieba_feed.pid, no window-title guessing.
chcp 65001 >nul
cd /d "%~dp0"
python tools\tieba_bridge.py --stop
ping -n 3 127.0.0.1 >nul
