#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""串行投喂：先把 specify 的存量条目发完，再自动切到 --watch 常驻。

为什么要串行：贴吧工作台的发布队列是全局单例，两个进程同时 start_batch
后到的那个会被拒（success=false），那一批就被记成"未起任务"。分开跑不冲突。

用法（由 Wrapper 用 CREATE_BREAKAWAY_FROM_JOB 拉起，脱离当前会话的作业对象）：
  python tools/chain_tieba.py --ids 502,504,... --then-watch 300

  --ids        第一段要投的 netdisk_links.id（逗号分隔）；空则跳过第一段
  --then-watch 第一段跑完后进入 watch 模式的扫描间隔秒数；0 = 不进入
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def run_stage(args: list[str], log_name: str, tag: str) -> int:
    log_path = os.path.join(ROOT, "data", log_name)
    with open(log_path, "ab", buffering=0) as f:
        f.write(("\n===== [%s] %s =====\n" % (time.strftime("%m-%d %H:%M:%S"), tag)).encode("utf-8"))
        f.flush()
        p = subprocess.Popen(
            [sys.executable, "-u", "tools/tieba_bridge.py"] + args,
            cwd=ROOT, stdin=subprocess.DEVNULL, stdout=f, stderr=subprocess.STDOUT,
        )
        return p.wait()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--ids", default="")
    ap.add_argument("--batch-size", type=int, default=10)
    ap.add_argument("--pause", type=int, default=30)
    ap.add_argument("--then-watch", type=int, default=0)
    ap.add_argument("--watch-max", type=int, default=5)
    args = ap.parse_args()

    if args.ids.strip():
        rc = run_stage(
            ["--ids", args.ids, "--batch-size", str(args.batch_size),
             "--pause", str(args.pause), "--publish", "--yes", "--headless"],
            "tieba_bulk2.log", "stage1 bulk ids=%s" % args.ids[:40],
        )
        print("stage1 rc=%s" % rc)
    else:
        print("stage1 skipped (no --ids)")

    if args.then_watch > 0:
        # 第一段结束再进常驻：这期间新抓的条目 id 都 > 基线，watch 会一次性补齐
        print("stage2 watch interval=%ss" % args.then_watch)
        run_stage(
            ["--watch", str(args.then_watch), "--watch-max", str(args.watch_max),
             "--publish", "--yes", "--headless"],
            "tieba_feed.log", "stage2 watch",
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
