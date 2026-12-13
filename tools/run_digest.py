# -*- coding: utf-8 -*-
"""把一条「汇总帖」真跑一遍：拉文档 → 全量落库 → 书名号剧名判重 → 真转存 → 进 X 队列。

和 tools/probe_digest.py 的区别：这个不 dry-run，网盘管家桥接会真的把资源转存到
config.netdisk.pk.target_dir（默认 /微博资源）并生成我方分享链接。

用法：
    # 先小范围验证（只处理前 2 个条目，走临时库，不污染正式队列）
    python -u tools/run_digest.py --url https://weibo.com/u/7982893314/RvIYnm1Uq --limit 2 --db data/_real.db

    # 正式跑（写正式库，剩下没处理的条目留在队列里，等 X 侧按 3~5 分钟一条慢慢发）
    python -u tools/run_digest.py --url https://weibo.com/u/7982893314/RvIYnm1Uq --db data/state.db

参数：
    --url    微博帖链接（最后一段是 mblogid）或直接给 mblogid
    --limit  本次最多处理几个条目（0 = 不限）。没处理的条目仍会落库，状态保持 new
    --db     覆盖 runtime.db；不传就用 config.json 里的正式库
    --post   只入队不转存（等价 dry-run）

注意：x.browser.auto_post=false 时，条目转存完会停在 held（已转存、待发帖），
不会往 X 上发任何东西 —— 想发的时候在管理页把总闸打开。
"""
from __future__ import annotations

import argparse
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src import cfg as C                      # noqa: E402
from src.pipeline import Pipeline             # noqa: E402
from src.store import Store                   # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", required=True, help="微博帖链接或 mblogid")
    ap.add_argument("--limit", type=int, default=0, help="本次最多处理几个条目，0=不限")
    ap.add_argument("--db", default="", help="覆盖 runtime.db")
    ap.add_argument("--post", action="store_true", help="只入队不转存（dry-run）")
    a = ap.parse_args()

    ident = a.url.rstrip("/").split("/")[-1].split("?")[0]

    cfg = C.load()
    if a.db:
        cfg["runtime"]["db"] = a.db
    cfg["runtime"]["dry_run"] = bool(a.post)
    if a.limit:
        cfg["weibo"]["digest_max_entries"] = a.limit

    p = Pipeline(cfg)
    print(f"== 库 {cfg['runtime']['db']} · dry_run={cfg['runtime']['dry_run']} "
          f"· 本轮上限 {cfg['weibo'].get('digest_max_entries', 0)} ==", flush=True)

    mb = p.wb.show(ident)
    if not mb:
        print(f"!! 拉不到这条微博：{ident}（Cookie 失效或 mid 不对）")
        return 2
    post = p.wb.to_post(mb, fetch_long=True, fetch_comments=False)
    print(f"== 微博 {post.mid} · {time.strftime('%m-%d %H:%M', time.localtime(post.created_at))} ==")
    print(f"   正文: {post.text[:80]}")
    print(f"   外链: {post.links}", flush=True)

    p.store.add_post(post.mid, post.uid, post.created_at, post.text, post.source_url,
                     True, "new", content_hash=Store.fingerprint(post.text, post.all_pics))

    r = p.process(post.mid)
    print("== 结果 ==", r.status, "|", r.detail, flush=True)

    print("== 条目状态 ==")
    for row in p.store.conn.execute(
            "SELECT mid,status,substr(text,1,26) t,substr(error,1,46) e "
            "FROM posts WHERE mid LIKE ? ORDER BY mid", (post.mid + "#%",)):
        print("   ", dict(row))

    print("== 转存结果 ==")
    for row in p.store.conn.execute(
            "SELECT mid,provider,status,substr(url,1,44) src,transfer_url,transfer_code,"
            "substr(msg,1,60) m FROM netdisk_links WHERE mid LIKE ? ORDER BY mid,id",
            (post.mid + "#%",)):
        print("   ", dict(row))

    print("== 汇总 ==", p.store.stats(), flush=True)
    sys.stdout.flush()
    os._exit(0)


if __name__ == "__main__":
    raise SystemExit(main())
