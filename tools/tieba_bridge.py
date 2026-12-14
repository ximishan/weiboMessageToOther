#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""weibo-x-pipeline -> 阿楠贴吧工作台 桥接

把 state.db 里「已转存成功」的百度网盘条目，拼成贴吧工作台 /api/parse_text
认识的文本块，换回标准 items，再交给 /api/publish/batch/start 批量发帖。

只走百度：provider=baidu 且 status=saved。
夸克 / 迅雷一律不取 —— 贴吧工作台的 parse_text 自己也会把非百度踢掉
（返回里的 skipped_non_baidu 就是这个计数）。

用法：
  # 只解析、落 items.json，不发帖
  python tools/tieba_bridge.py --limit 5 --out data/tieba_items.json

  # 真发（会写进贴吧，必须显式 --yes）
  python tools/tieba_bridge.py --limit 5 --publish --yes

  # 全量
  python tools/tieba_bridge.py --publish --yes --interval-min 300 --interval-max 480
"""
from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
import time
import urllib.error
import urllib.request

# 更衣室：工作台默认 8899（启动日志与 netstat 实测都是这个端口）
DEFAULT_API = "http://127.0.0.1:8899"
DEFAULT_DB = r"D:/weibo-x-pipeline/data/state.db"

# save_fid 里的类型前缀，S-/A-/Z-/W-/L-/C-/H- 这类；去掉后再当标题
PREFIX_RE = re.compile(r"^[A-Za-z]{1,2}-")
# 书名号内的剧名，优先当 core_name
BOOK_RE = re.compile(r"《([^》]+)》")


def http_json(url: str, payload: dict | None = None, timeout: int = 120) -> dict:
    """统一发 JSON 请求。payload=None 走 GET。"""
    data = None
    headers = {"Accept": "application/json"}
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"
    req = urllib.request.Request(url, data=data, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8", "replace")
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        raise RuntimeError(f"非 JSON 响应 {url}: {raw[:300]}")


def pick_rows(db: str, limit: int, only_ids: list[int] | None) -> list[dict]:
    """取已转存的百度条目。transfer_url 是「自己重新分享」的地址，优先用它。"""
    if not db:
        raise SystemExit("缺 --db")
    con = sqlite3.connect(db)
    con.row_factory = sqlite3.Row
    sql = (
        "select id, mid, url, passcode, transfer_url, transfer_code, save_fid "
        "from netdisk_links "
        "where url like '%pan.baidu.com%' and status='saved' "
    )
    args: list = []
    if only_ids:
        sql += "and id in (" + ",".join("?" * len(only_ids)) + ") "
        args += only_ids
    sql += "order by id asc"
    if limit > 0:
        sql += " limit ?"
        args.append(limit)
    rows = [dict(r) for r in con.execute(sql, args)]
    con.close()
    return rows


def drama_title(save_fid: str, fallback: str = "") -> tuple[str, str]:
    """返回 (标题, 剧名)。标题去掉 S- 这种前缀；剧名取书名号内。"""
    name = (save_fid or "").rsplit("/", 1)[-1].strip()
    name = PREFIX_RE.sub("", name).strip()
    if not name:
        name = fallback.strip()
    m = BOOK_RE.search(name)
    core = m.group(1).strip() if m else name
    return name, core


def build_text(rows: list[dict]) -> tuple[str, list[dict]]:
    """拼成贴吧工作台解析引擎吃的文本块，块间空行分隔。

    用 transfer_url（自己重分享）+ transfer_code 作密码 —— 这样发出去的是
    自己的链接，原帖删了也不影响；工作台那边就不必再 do_transfer 转存一遍。

    每块三行：标题 / 一句正文 / 链接。正文这行不能省 —— parse_text 拿它
    填 publish_content，只剩一行链接的话发出去是空帖，吧务一眼删。
    """
    blocks: list[str] = []
    dropped: list[dict] = []
    for r in rows:
        title, _core = drama_title(r.get("save_fid", ""), fallback=f"item{r['id']}")
        base = (r.get("transfer_url") or "").strip()
        if not base:
            # 没转存成功就没有自己的链接，不能发别人的（随时失效）
            dropped.append({"id": r["id"], "reason": "no transfer_url"})
            continue
        pwd = (r.get("transfer_code") or r.get("passcode") or "").strip()
        link = base if "?" in base else f"{base}?pwd={pwd}"
        blocks.append(f"{title}\n全集整理好了，链接自取\n链接：{link}")
    return "\n\n".join(blocks), dropped


def parse_via_workbench(api: str, text: str, batch: int = 20) -> list[dict]:
    """按批喂 /api/parse_text，合回 items。

    单次文本过大时工作台解析会慢，按 block 数切批。
    """
    blocks = [b for b in text.split("\n\n") if b.strip()]
    out: list[dict] = []
    stats = {"total": 0, "skipped_non_baidu": 0, "skipped_keywords": 0}
    for i in range(0, len(blocks), batch):
        chunk = "\n\n".join(blocks[i : i + batch])
        res = http_json(
            f"{api.rstrip('/')}/api/parse_text",
            {"text": chunk, "rules": {"joinPwd": True, "custom_keywords": []}},
        )
        if not res.get("success"):
            raise RuntimeError(f"parse_text 失败: {str(res)[:300]}")
        for k in stats:
            stats[k] += int(res.get(k) or 0)
        out.extend(res.get("items") or [])
    return out, stats


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="微博百度网盘条目 -> 贴吧工作台")
    ap.add_argument("--db", default=DEFAULT_DB)
    ap.add_argument("--api", default=DEFAULT_API)
    ap.add_argument("--limit", type=int, default=0, help="最多取几条，0=全部")
    ap.add_argument("--ids", default="", help="只处理这些 id，逗号分隔")
    ap.add_argument("--out", default="data/tieba_items.json", help="解析结果落盘路径")
    ap.add_argument("--publish", action="store_true", help="真发帖（需同时给 --yes）")
    ap.add_argument("--yes", action="store_true", help="确认执行发帖")
    ap.add_argument("--interval-min", type=int, default=300)
    ap.add_argument("--interval-max", type=int, default=480)
    ap.add_argument("--headless", action="store_true")
    args = ap.parse_args(argv)

    ids = [int(x) for x in args.ids.split(",") if x.strip().isdigit()] if args.ids else None
    rows = pick_rows(args.db, args.limit, ids)
    if not rows:
        print("没有可用的百度条目（provider=baidu 且 status=saved）")
        return 1
    print(f"取到 {len(rows)} 条百度记录")

    text, dropped = build_text(rows)
    if dropped:
        print(f"跳过 {len(dropped)} 条无 transfer_url 的记录: {[d['id'] for d in dropped][:10]}")
    if not text.strip():
        print("拼出的文本为空，退出")
        return 1

    try:
        items, stats = parse_via_workbench(args.api, text)
    except urllib.error.URLError as e:
        print(f"连不上贴吧工作台 {args.api}：{e}")
        print("先确认 AnanTieba.exe 在跑、8899 在监听")
        return 2

    print(
        f"解析得到 {len(items)} 条 | skipped_non_baidu={stats['skipped_non_baidu']} "
        f"skipped_keywords={stats['skipped_keywords']}"
    )
    only_baidu = [i for i in items if i.get("has_baidu_pan")]
    for it in only_baidu[:5]:
        print(
            f"  - [{it['id']}] {it.get('title','')[:28]} | {it.get('pan_type')} "
            f"| {it.get('pan_full_url','')[:52]} | 吧={it.get('target_forum')}"
        )
    # 只发百度：带别的网盘的一律剔掉，避免帖子被吧务按广告删
    bad = [i["id"] for i in items if not i.get("has_baidu_pan")]
    if bad:
        print(f"剔除 {len(bad)} 条非百度 item: {bad[:10]}")

    with open(args.out, "w", encoding="utf-8") as f:
        json.dump({"generated_at": int(time.time()), "count": len(only_baidu), "items": only_baidu}, f,
                  ensure_ascii=False, indent=2)
    print(f"已写入 {args.out}")

    if not args.publish:
        print("仅解析，未发帖。要发加 --publish --yes")
        return 0
    if not args.yes:
        print("缺 --yes，拒绝发帖")
        return 3

    cfg = http_json(f"{args.api.rstrip('/')}/api/config")
    cookie = (cfg.get("config") or cfg).get("cookie") or ""
    if not cookie:
        print("工作台没有贴吧 cookie，先在界面里导入")
        return 4

    payload = {
        "items": only_baidu,
        "cookie": cookie,
        "interval_min": args.interval_min,
        "interval_max": args.interval_max,
        "headless": bool(args.headless),
    }
    res = http_json(f"{args.api.rstrip('/')}/api/publish/batch/start", payload)
    print("batch/start ->", json.dumps(res, ensure_ascii=False)[:500])
    return 0 if res.get("success") else 5


if __name__ == "__main__":
    sys.exit(main())
