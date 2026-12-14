#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""weibo-x-pipeline -> 阿楠贴吧工作台：只投喂，转存换链全交给它

数据源：state.db 的 netdisk_links 里的百度网盘条目，用**原始链接 + 提取码**，
不用本地 transfer_url —— 本地不做转存，工作台自己转、自己换链、自己 AI 改写。

三段接口：
  1) POST /api/parse_text            文本块 -> items（它自己踢掉非百度）
  2) POST /api/pipeline/prepare      do_transfer=True -> 转存 + 换链 + 改写
                                     回包里 own_pan_url / publish_title / publish_content 都是成品
  3) POST /api/publish/batch/start   批量发帖（异步，返回后要轮询）
     GET  /api/publish/batch/status  轮询 running / done / results

台账 data/tieba_posted.json 按 netdisk_links.id 记录已投条目，重跑不重复发。

用法：
  # 只看会投什么，不发帖（默认就是这个）
  python tools/tieba_bridge.py --limit 5

  # 真发 5 条
  python tools/tieba_bridge.py --limit 5 --publish --yes

  # 常驻：每 300 秒扫一次库，有新抓到的百度条目就投（配合微博抓取用）
  python tools/tieba_bridge.py --watch 300 --publish --yes
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
import time
import urllib.error
import urllib.request

DEFAULT_API = "http://127.0.0.1:8899"
DEFAULT_DB = r"D:/weibo-x-pipeline/data/state.db"
HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_LEDGER = os.path.join(os.path.dirname(HERE), "data", "tieba_posted.json")

PREFIX_RE = re.compile(r"^[A-Za-z]{1,2}-")
BOOK_RE = re.compile(r"《([^》]+)》")
# 微博原文里的 emoji / 零宽字符，抓下来会进标题
JUNK_RE = re.compile("[\U0001F000-\U0001FAFF\u2600-\u27BF\uFE0F\u200b-\u200f\u2190-\u21FF]")
# "x:" / "d:" / "🍚：" 这种纯标记行，不是剧名
MARK_RE = re.compile(r"^[A-Za-z\u4e00-\u9fa5]{0,3}\s*[:：]\s*$")
# 只认百度：夸克/迅雷/阿里交给工作台自己踢，但本地先粗筛一次省流量
BAIDU_HOSTS = ("pan.baidu.com", "eyun.baidu.com")


# ---------------------------------------------------------------- HTTP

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


# ---------------------------------------------------------------- 数据源

def pick_rows(db: str, limit: int, only_ids: list[int] | None) -> list[dict]:
    """取百度条目。不筛 status —— 没转存的、转存失败的都要，工作台会自己转。"""
    if not os.path.exists(db):
        raise SystemExit(f"数据库不存在: {db}")
    con = sqlite3.connect(db)
    con.row_factory = sqlite3.Row
    sql = (
        "select n.id, n.mid, n.url, n.passcode, n.save_fid, n.status, "
        "p.text as post_text "
        "from netdisk_links n left join posts p on p.mid = n.mid "
        "where (n.url like '%pan.baidu.com%' or n.url like '%eyun.baidu.com%') "
    )
    args: list = []
    if only_ids:
        sql += "and n.id in (" + ",".join("?" * len(only_ids)) + ") "
        args += only_ids
    sql += "order by n.id asc"
    if limit > 0:
        sql += " limit ?"
        args.append(limit)
    rows = [dict(r) for r in con.execute(sql, args)]
    con.close()
    return rows


def clean_post_text(text: str) -> list[str]:
    """把微博原文切成「候选剧名行」：去 emoji、去纯标记行、去空行。"""
    lines: list[str] = []
    for raw in (text or "").split("\n"):
        s = JUNK_RE.sub("", raw).strip()
        s = s.strip("：:，,。.、 ")
        if not s or MARK_RE.match(s):
            continue
        lines.append(s)
    return lines


def drama_title(save_fid: str, post_text: str = "", fallback: str = "") -> tuple[str, str]:
    """返回 (标题, 剧名)。

    标题来源优先级：
      1. save_fid 里的书名号（最准，抓取时按剧名建的目录）
      2. 微博原文里的书名号
      3. 微博原文里最长的一行（去掉 emoji 和 x:/d: 这种标记后）
      4. save_fid 的目录名（可能被截断成 "1214" 这种）
    剧名 = 书名号内，没有就用标题主体。
    """
    name = (save_fid or "").rsplit("/", 1)[-1].strip()
    name = PREFIX_RE.sub("", name).strip()

    for src in (name, post_text or ""):
        m = BOOK_RE.search(src or "")
        if m:
            core = m.group(1).strip()
            return (name if m.group(0) in (name or "") else m.group(0)), core

    lines = clean_post_text(post_text)
    if lines:
        best = max(lines, key=len)
        # 原文常带"完结(新)""04"这类尾巴，超过 40 字的多半是正文不是标题
        if len(best) <= 40:
            return best, best

    if not name:
        name = fallback.strip()
    return name, name


def build_text(rows: list[dict]) -> tuple[str, list[dict]]:
    """拼成 parse_text 吃的文本块：标题 / 一句正文 / 原始链接（带 pwd）。

    正文那行不能省 —— parse_text 拿它填 publish_content 的种子，只剩裸链的话
    发出去是空帖（虽然 prepare 阶段会被 AI 改写覆盖，但留着做兜底）。
    """
    blocks: list[str] = []
    dropped: list[dict] = []
    for r in rows:
        title, _core = drama_title(r.get("save_fid", ""), r.get("post_text") or "", fallback=f"item{r['id']}")
        url = (r.get("url") or "").strip()
        if not url:
            dropped.append({"id": r["id"], "reason": "empty url"})
            continue
        pwd = (r.get("passcode") or "").strip()
        # url 自带 ?pwd= 的别再拼一次
        if pwd and "pwd=" not in url:
            link = f"{url}{'&' if '?' in url else '?'}pwd={pwd}"
        else:
            link = url
        blocks.append(f"{title}\n全集整理好了，链接自取\n链接：{link}")
    return "\n\n".join(blocks), dropped


# ---------------------------------------------------------------- 台账

def load_ledger(path: str) -> dict:
    if not os.path.exists(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_ledger(path: str, ledger: dict) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(ledger, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


# ---------------------------------------------------------------- 三段流程

def parse_text(api: str, text: str, batch: int = 20) -> tuple[list[dict], dict]:
    """按块切批喂 parse_text，合回 items。"""
    blocks = [b for b in text.split("\n\n") if b.strip()]
    out: list[dict] = []
    stats = {"total": 0, "skipped_non_baidu": 0, "skipped_keywords": 0}
    for i in range(0, len(blocks), batch):
        chunk = "\n\n".join(blocks[i: i + batch])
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


def prepare(api: str, items: list[dict]) -> list[dict]:
    """转存 + 换链 + AI 改写。这一步最慢，单条 20~90 秒不等。"""
    res = http_json(
        f"{api.rstrip('/')}/api/pipeline/prepare",
        {"items": items, "do_transfer": True, "do_rewrite": True, "do_dedup_images": False},
        timeout=3600,
    )
    print("  prepare ->", str(res.get("message"))[:160])
    return res.get("items") or []


def start_batch(api: str, items: list[dict], cookie: str, imin: int, imax: int, headless: bool) -> dict:
    return http_json(
        f"{api.rstrip('/')}/api/publish/batch/start",
        {
            "items": items,
            "cookie": cookie,
            "interval_min": imin,
            "interval_max": imax,
            "headless": headless,
        },
        timeout=120,
    )


def wait_batch(api: str, timeout: int = 3600, interval: int = 15) -> dict:
    """轮询到 running=false。工作台按条间隔发，条数多时很久，timeout 给够。"""
    t0 = time.time()
    last = ""
    while True:
        try:
            st = http_json(f"{api.rstrip('/')}/api/publish/batch/status", timeout=60)
        except Exception as e:
            print(f"  [poll] 读状态失败：{type(e).__name__} {e}")
            time.sleep(interval)
            continue
        # 字段名是 completed / succeeded / failed，不是 done；current_title 结束时为空
        cur = f"{st.get('completed')}/{st.get('total')} ok={st.get('succeeded')} fail={st.get('failed')} {str(st.get('current_title') or '')[:24]}"
        if cur != last:
            print(f"  [poll] running={st.get('running')} {cur}")
            last = cur
        if not st.get("running"):
            return st
        if time.time() - t0 > timeout:
            print(f"  [poll] 超过 {timeout}s 未结束，先返回当前状态")
            st["timeout"] = True
            return st
        time.sleep(interval)


# ---------------------------------------------------------------- 单批处理

def fix_own_url(it: dict) -> dict:
    """工作台偶尔给出 own_pan_url 是 `?pwd=` 空尾，但 own_pan_pwd 有值。
    这里补回密码，避免发出去是个要手动问密码的死链。"""
    u = (it.get("own_pan_url") or "").strip()
    pwd = (it.get("own_pan_pwd") or "").strip()
    if not u or not pwd:
        return it
    if u.endswith("pwd="):
        it["own_pan_url"] = u + pwd
    elif "pwd=" not in u:
        it["own_pan_url"] = u + ("&" if "?" in u else "?") + "pwd=" + pwd
    return it


def process_batch(api: str, rows: list[dict], args, ledger: dict) -> int:
    """跑完一批，返回成功发帖数。"""
    text, dropped = build_text(rows)
    if dropped:
        print(f"  跳过 {len(dropped)} 条无链接记录: {[d['id'] for d in dropped][:8]}")
    if not text.strip():
        print("  拼出的文本为空")
        return 0

    items, stats = parse_text(api, text)
    print(f"  parse_text: {len(items)} 条 | 非百度剔除 {stats['skipped_non_baidu']} | 关键词剔除 {stats['skipped_keywords']}")
    if not items:
        return 0

    # 建立 pan_url -> netdisk.id 的反查，台账要按本地 id 记账
    url2id: dict[str, int] = {}
    for r in rows:
        u = (r.get("url") or "").split("?")[0].rstrip("/")
        if u:
            url2id[u] = r["id"]

    prepared = prepare(api, items)
    for it in prepared:
        fix_own_url(it)
    ready = [i for i in prepared if i.get("preparation_status") == "ready"]
    bad = [i for i in prepared if i.get("preparation_status") != "ready"]
    for i in bad:
        print(f"  ✗ 预处理失败 {i.get('title','')[:24]} | {str(i.get('preparation_error') or i.get('transfer_error') or '')[:90]}")
    if not ready:
        print("  没有可发的条目")
        return 0

    for i in ready[:5]:
        # 不截断 URL：?pwd=8888 正好落在第 52 字符后被切掉过，看着像密码为空
        print(f"  ✓ {i.get('publish_title','')[:30]} | 吧={i.get('target_forum')} | {i.get('own_pan_url')}")

    if not args.publish:
        print("  仅预览，未发帖。要发加 --publish --yes")
        return 0
    if not args.yes:
        print("  缺 --yes，拒绝发帖")
        return 0

    # /api/config 的 cookie 在顶层，不在 config 子对象里；config 这个键本身是 null
    cfg_res = http_json(f"{api.rstrip('/')}/api/config")
    cfg = cfg_res.get("config") if isinstance(cfg_res.get("config"), dict) else cfg_res
    cookie = (cfg.get("cookie") or "").strip()
    if not cookie:
        print("  工作台没有贴吧 cookie，先在界面里导入")
        return 0

    # 工作台配置里的 publish_interval_min 是硬下限，传更小会被它自己抬回去，
    # 所以本地先对齐，避免"我传了 60 它说 300"这种误会
    cfg_min = int(cfg.get("publish_interval_min") or 0)
    cfg_max = int(cfg.get("publish_interval_max") or 0)
    imin = max(args.interval_min, cfg_min)
    imax = max(args.interval_max, cfg_max, imin)
    if imin != args.interval_min or imax != args.interval_max:
        print(f"  间隔按工作台配置对齐：{args.interval_min}~{args.interval_max} -> {imin}~{imax} 秒")

    res = start_batch(api, ready, cookie, imin, imax, args.headless)
    print("  batch/start ->", json.dumps(res, ensure_ascii=False)[:260])
    if not res.get("success"):
        return 0

    st = wait_batch(api)
    ok = 0
    # results 的元素是 {id, success, post_url, error, item:{...}}，标题在 item 里
    for r in (st.get("results") or []):
        it = r.get("item") or {}
        title = str(it.get("publish_title") or r.get("title") or it.get("title") or "")
        post_url = r.get("post_url") or ""
        if r.get("success") and post_url:
            key = (it.get("pan_url") or "").split("?")[0].rstrip("/")
            nid = url2id.get(key)
            if nid:
                ledger[str(nid)] = {
                    "tid": post_url.rstrip("/").split("/")[-1],
                    "post_url": post_url,
                    "title": title,
                    "at": int(time.time()),
                }
                ok += 1
            print(f"  🎉 {title[:28]} -> {post_url}")
        elif not r.get("success"):
            print(f"  ✗ {title[:28]} | {str(r.get('error') or r.get('short_error'))[:100]}")
    save_ledger(args.ledger, ledger)
    print(f"  本批成功 {ok} / {len(ready)}")
    return ok


# ---------------------------------------------------------------- 主流程

def pid_path(ledger: str) -> str:
    return os.path.join(os.path.dirname(os.path.abspath(ledger)), "tieba_feed.pid")


def stop_watch(args) -> int:
    """杀 --watch 实例：读 pid 文件，taskkill。纯 python，不依赖外部命令。"""
    pf = pid_path(args.ledger)
    if not os.path.exists(pf):
        print(f"没有 pid 文件 {pf}，可能没在跑")
        return 0
    try:
        pid = int(open(pf).read().strip())
    except Exception:
        print(f"pid 文件内容不合法：{pf}")
        return 1
    try:
        # 先确认这个 pid 确实是我们的进程，避免 pid 复用误杀
        cmd = os.popen(f'tasklist /FI "PID eq {pid}" /FO CSV /NH').read()
        if "python" not in cmd.lower():
            print(f"pid {pid} 不是 python 进程，跳过\n{cmd.strip()[:120]}")
            os.remove(pf)
            return 1
        os.system(f"taskkill /PID {pid} /F >nul 2>&1")
        print(f"已停 pid {pid}")
    except Exception as e:
        print(f"停止失败：{type(e).__name__} {e}")
        return 1
    finally:
        if os.path.exists(pf):
            try:
                os.remove(pf)
            except OSError:
                pass
    return 0


def run_once(api: str, rows: list[dict], args, ledger: dict) -> int:
    total = 0
    size = max(1, args.batch_size)
    for i in range(0, len(rows), size):
        chunk = rows[i: i + size]
        print(f"\n=== 批次 {i // size + 1}/{(len(rows) + size - 1) // size} 共 {len(chunk)} 条 ===")
        total += process_batch(api, chunk, args, ledger)
        if args.pause and i + size < len(rows):
            print(f"  批间休息 {args.pause}s")
            time.sleep(args.pause)
    return total


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="微博百度网盘条目 -> 贴吧工作台（本地不转存）")
    ap.add_argument("--db", default=DEFAULT_DB)
    ap.add_argument("--api", default=DEFAULT_API)
    ap.add_argument("--ledger", default=DEFAULT_LEDGER)
    ap.add_argument("--limit", type=int, default=0, help="最多取几条，0=全部")
    ap.add_argument("--ids", default="", help="只处理这些 netdisk_links.id，逗号分隔")
    ap.add_argument("--batch-size", type=int, default=5, help="每批多少条进 prepare")
    ap.add_argument("--pause", type=int, default=30, help="批间休息秒数")
    ap.add_argument("--publish", action="store_true", help="真发帖（需同时给 --yes）")
    ap.add_argument("--yes", action="store_true", help="确认执行发帖")
    ap.add_argument("--interval-min", type=int, default=300,
                    help="条间隔下限秒。工作台配置项 publish_interval_min 是硬下限，传更小会被抬回去")
    ap.add_argument("--interval-max", type=int, default=480)
    ap.add_argument("--headless", action="store_true", default=True)
    ap.add_argument("--no-headless", dest="headless", action="store_false")
    ap.add_argument("--reset-ledger", action="store_true", help="清空台账，允许重发")
    ap.add_argument("--plan", action="store_true", help="只打印待投清单，不 prepare 不发布")
    ap.add_argument("--watch", type=int, default=0, help="常驻模式：每 N 秒扫一次库，投新条目")
    ap.add_argument("--watch-max", type=int, default=5, help="常驻模式每轮最多投几条，默认 5")
    ap.add_argument("--backfill", action="store_true",
                    help="常驻模式下也补投存量（默认只投启动后新抓到的）")
    ap.add_argument("--stop", action="store_true", help="停掉正在跑的 --watch 实例（读 data/tieba_feed.pid）")
    args = ap.parse_args(argv)

    if args.reset_ledger and os.path.exists(args.ledger):
        os.remove(args.ledger)
        print(f"已清空台账 {args.ledger}")

    ids = [int(x) for x in args.ids.split(",") if x.strip().isdigit()] if args.ids else None

    if args.stop:
        return stop_watch(args)

    if args.watch > 0:
        # 基线：启动时库里最大的 id。只投「基线之后」新抓到的，
        # 避免一启动就把存量 70 多条全转存一遍（工作台盘吃不消，发帖也要排 6 小时）
        base_rows = pick_rows(args.db, 0, None)
        baseline = max((r["id"] for r in base_rows), default=0)
        backlog = len([r for r in base_rows if str(r["id"]) not in load_ledger(args.ledger)])
        print(f"常驻模式 | 每 {args.watch}s 扫一次 | 基线 id={baseline}")
        print(f"存量未投 {backlog} 条（不自动补投，要用 --backfill 或直接跑一次不带 --watch 的）")
        pf = pid_path(args.ledger)
        # 已有实例在跑就别再起一个：两个 watch 会同时投同一批，工作台会重复转存
        if os.path.exists(pf):
            try:
                old = int(open(pf).read().strip())
                out = os.popen(f'tasklist /FI "PID eq {old}" /FO CSV /NH').read()
                if "python" in out.lower():
                    print(f"已有实例在跑（pid {old}），先 --stop 或 stop_tieba.cmd")
                    return 1
            except Exception:
                pass
        os.makedirs(os.path.dirname(pf), exist_ok=True)
        with open(pf, "w") as f:
            f.write(str(os.getpid()))
        print(f"pid {os.getpid()} 写入 {pf}，停用 stop_tieba.cmd 或 --stop")
        seen_empty = 0
        while True:
            ledger = load_ledger(args.ledger)
            rows = pick_rows(args.db, 0, ids)
            if args.backfill:
                todo = [r for r in rows if str(r["id"]) not in ledger]
            else:
                todo = [r for r in rows if r["id"] > baseline and str(r["id"]) not in ledger]
            if todo:
                cap = args.watch_max or len(todo)
                todo = todo[:cap]
                print(f"\n[{time.strftime('%H:%M:%S')}] 发现 {len(todo)} 条新百度条目，开始投喂")
                run_once(args.api, todo, args, ledger)
                for r in todo:
                    baseline = max(baseline, r["id"])
                seen_empty = 0
            else:
                seen_empty += 1
                if seen_empty % 10 == 1:
                    print(f"[{time.strftime('%H:%M:%S')}] 无新增（累计已投 {len(ledger)} 条）")
            time.sleep(args.watch)
        return 0

    rows = pick_rows(args.db, args.limit, ids)
    if not rows:
        print("库里没有百度网盘条目")
        return 1

    ledger = load_ledger(args.ledger)
    todo = [r for r in rows if str(r["id"]) not in ledger]
    print(f"取到 {len(rows)} 条百度记录 | 台账已投 {len(ledger)} | 本次待投 {len(todo)}")
    if not todo:
        print("全部已投过。要重发加 --reset-ledger，或指定 --ids")
        return 0

    if args.plan:
        print(f"\n待投清单（{len(todo)} 条）：")
        for r in todo:
            title, _ = drama_title(r.get("save_fid", ""), r.get("post_text") or "", fallback=f"item{r['id']}")
            print(f"  [{r['id']}] {title[:30]} | {r['url']}")
        print(f"\n共 {len(todo)} 条。去掉 --plan 就会真跑 prepare（会真转存，占工作台盘空间）")
        return 0

    ok = run_once(args.api, todo, args, ledger)
    print(f"\n合计成功 {ok} 条")
    return 0


if __name__ == "__main__":
    sys.exit(main())
