# -*- coding: utf-8 -*-
"""汇总帖展开自测：拉文档 → 全部条目落库 → 按书名号剧名判重 → 其余进队列。

不转存、不发帖（dry-run + auto_post=false），只验证判重与落库。
用法：python -u tools/probe_digest.py [文档链接]
"""
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src import cfg as C
from src import titles
from src.pipeline import Pipeline
from src.weibo import Post

DOC = (sys.argv[1] if len(sys.argv) > 1
       else "https://sdocapp.com/s/m9Cwm2RKq4NfieDW4")

print("== 剧名判定 ==")
for t in ["《漫剧AA》12", "《漫剧AA》1-13（🔥）", "《漫剧BB》花絮", "听雪 1-8 🍚"]:
    print(f"   {t!r} → {titles.drama_key(t)!r}")

DB = "data/_digest_test.db"
if os.path.exists(DB):
    os.remove(DB)

cfg = C.load()
cfg["runtime"]["db"] = DB
cfg["runtime"]["dry_run"] = True
cfg["weibo"]["digest_max_entries"] = 3
cfg["netdisk"]["pk"]["enabled"] = False   # 自测不碰网盘，避免拉起桥接子进程

p = Pipeline(cfg)
# 造一条「已经发过」的旧帖：书名号内容与文档第 1 条一致
p.store.add_post("OLD1", "7982893314", int(time.time()) - 3600,
                 "《小偏星》12 资源", "https://weibo.com/x/y", True, "posted")

post = Post(mid="5375610475250558", uid="7982893314", created_at=int(time.time()),
            text="定时4【1213汇总】http://t.cn/AXQv7tz1",
            source_url="https://weibo.com/7982893314/RvIYnm1Uq",
            links=[DOC])
p.store.add_post(post.mid, post.uid, post.created_at, post.text, post.source_url, True, "new")

r = p.process(post.mid)
print("== 结果 ==", r.status, "|", r.detail)
print("== 落库条目（前 8 条）==")
for row in p.store.conn.execute(
        "SELECT mid,status,substr(text,1,22) t,substr(error,1,40) e FROM posts ORDER BY mid LIMIT 8"):
    print("   ", dict(row))
print("子条目总数:", p.store.conn.execute(
    "SELECT COUNT(*) c FROM posts WHERE mid LIKE '%#%'").fetchone()["c"])
print("链接总数:", p.store.conn.execute("SELECT COUNT(*) c FROM netdisk_links").fetchone()["c"])
sys.stdout.flush()
os._exit(0)
