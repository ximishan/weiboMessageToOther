# -*- coding: utf-8 -*-
"""验证：正文里以超链接形式出现的网盘链接能不能被提出来。

之前 html_body_and_links 只认 t.cn / sinaurl，pan.quark.cn 的 <a href> 被换成
「网页链接」四个字、URL 丢掉，导致库里大量 has_netdisk=1 但零链接的帖。
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src import cfg as C, linkx          # noqa: E402
from src.weibo import WeiboClient        # noqa: E402

cfg = C.load()
uid = sys.argv[1] if len(sys.argv) > 1 else (C.weibo_uids(cfg) or [""])[0]
cookie = (cfg["weibo"].get("cookie") or "").strip()
wb = WeiboClient(cookie=cookie, uid=uid)

rows = wb.timeline_page(uid, 1)
print(f"第一页 {len(rows)} 条")
hit = 0
for mb in rows[:12]:
    raw = mb.get("text", "") or ""
    if "<a" not in raw:
        continue
    p = wb.to_post(mb, fetch_long=True, fetch_comments=False)
    links = linkx.extract_links(p.all_text)
    if not links:
        continue
    hit += 1
    print("-" * 70)
    print("mid", p.mid, "| 正文:", p.text.replace("\n", " / ")[:90])
    print("  p.links =", p.links)
    for l in links:
        print("  →", l)
    if hit >= 4:
        break
print(f"\n命中 {hit} 条带网盘链接的帖")
