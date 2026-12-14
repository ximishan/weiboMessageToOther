#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""脱离终端启动贴吧投喂进程。

为什么要这个 launcher：
- cmd 里的 `start ... >> log` 重定向经常拿不到子进程输出（句柄在 start 那层被吞），
  日志一直 0 字节，出问题无从排查；
- PowerShell 的 Start-Process -RedirectStandardOutput 在本机会炸
  （环境变量字典里 HTTPS_PROXY / https_proxy 大小写冲突）；
- 这里用 subprocess + DETACHED_PROCESS，父子脱钩、stdout 直接绑到文件，两边的坑都绕开。

    python tools/launch_tieba.py            # 默认 --watch 300 --watch-max 5，带 --publish
    python tools/launch_tieba.py --plan     # 只扫不投，起一个空转实例（调试用）
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LOG = ROOT / "data" / "tieba_feed.log"
PID = ROOT / "data" / "tieba_feed.pid"

# DETACHED_PROCESS(0x8) + CREATE_NEW_PROCESS_GROUP(0x200)：父进程退出后子进程继续跑
FLAGS = 0x00000008 | 0x00000200


def already_running() -> int:
    """按 pid 文件判断；pid 被复用的情况靠命令行再校一次。"""
    if not PID.exists():
        return 0
    try:
        pid = int(PID.read_text().strip() or 0)
    except Exception:
        return 0
    if pid <= 0:
        return 0
    try:
        out = subprocess.run(
            ["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
            capture_output=True, text=True, timeout=15,
        ).stdout or ""
    except Exception:
        return 0
    return pid if "python" in out.lower() else 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--plan", action="store_true", help="只扫不投（调试用）")
    ap.add_argument("--watch", type=int, default=300)
    ap.add_argument("--watch-max", type=int, default=5)
    ap.add_argument("--backfill", action="store_true", help="连存量一起投")
    args = ap.parse_args()

    pid = already_running()
    if pid:
        print(f"已在运行 pid={pid}，先 stop_tieba.cmd 或 python tools/tieba_bridge.py --stop")
        return 1

    cmd = [sys.executable, "-u", "tools/tieba_bridge.py",
           "--watch", str(args.watch), "--watch-max", str(args.watch_max)]
    if args.plan:
        cmd.append("--plan")
    else:
        cmd += ["--publish", "--yes", "--headless"]
    if args.backfill:
        cmd.append("--backfill")

    LOG.parent.mkdir(parents=True, exist_ok=True)
    # 追加写，保留历史；不截断，出问题能往前翻
    f = open(LOG, "ab", buffering=0)
    p = subprocess.Popen(
        cmd, cwd=str(ROOT), stdout=f, stderr=subprocess.STDOUT,
        stdin=subprocess.DEVNULL, creationflags=FLAGS, close_fds=True,
    )
    # pid 文件由 tieba_bridge 自己写：这里先写会造成「自己检测到自己已在跑」
    # （bridge 启动时读 pid 文件判重），新实例刚起来就自我否决退出。
    print(f"launched pid={p.pid}")
    print(f"  cmd: {' '.join(cmd)}")
    print(f"  log: {LOG}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
