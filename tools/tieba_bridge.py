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
import shutil
import sqlite3
import sys
import time
import urllib.error
import urllib.request

DEFAULT_API = "http://127.0.0.1:8899"
DEFAULT_DB = r"D:/weibo-x-pipeline/data/state.db"
HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_LEDGER = os.path.join(os.path.dirname(HERE), "data", "tieba_posted.json")
# 工作台自己的发布台账（它每次发帖都会写）；--rebuild-ledger 从这里反查补录
DEFAULT_WB_LEDGER = os.path.join(
    os.environ.get("LOCALAPPDATA", os.path.expanduser("~/AppData/Local")),
    "Anan", "TiebaWorkbench", "data", "published_posts.json",
)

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
    """读台账。主文件坏了就退到 .bak，再坏就重放 history.jsonl 的最后一条快照。"""
    for p in (path, path + ".bak"):
        if not os.path.exists(p):
            continue
        try:
            with open(p, "r", encoding="utf-8") as f:
                d = json.load(f)
            if isinstance(d, dict):
                return d
        except Exception:
            continue
    # 兜底：从追加式历史里捞最后一个完整快照
    hist = ledger_history_path(path)
    if os.path.exists(hist):
        last = None
        with open(hist, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line:
                    last = line
        if last:
            try:
                return json.loads(last).get("entries") or {}
            except Exception:
                pass
    return {}


def ledger_history_path(path: str) -> str:
    return os.path.join(os.path.dirname(os.path.abspath(path)), "tieba_posted_history.jsonl")


def save_ledger(path: str, ledger: dict) -> None:
    """原子写 + 滚动备份 + 追加式历史。

    发帖记录是不可再生的（发了就发了，找不回 tid），所以:
      1) 先写 .tmp，fsync 落盘，再 os.replace —— 断电不会留半个文件
      2) 覆盖前把旧内容复制成 .bak
      3) 每次变更往 history.jsonl 追加一整份快照，只增不改，误删主文件也能重建
    """
    d = os.path.dirname(os.path.abspath(path))
    os.makedirs(d, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(ledger, f, ensure_ascii=False, indent=2)
        f.flush()
        os.fsync(f.fileno())
    if os.path.exists(path):
        try:
            shutil.copyfile(path, path + ".bak")
        except Exception:
            pass
    os.replace(tmp, path)
    try:
        with open(ledger_history_path(path), "a", encoding="utf-8") as f:
            f.write(json.dumps({"at": int(time.time()), "entries": ledger}, ensure_ascii=False) + "\n")
            f.flush()
            os.fsync(f.fileno())
    except Exception:
        pass


def published_log_path(ledger_path: str) -> str:
    return os.path.join(os.path.dirname(os.path.abspath(ledger_path)), "tieba_published.jsonl")


def log_published(ledger_path: str, rec: dict) -> None:
    """追加一条已发帖记录（一行一帖），只增不改。

    主台账是一个 netdisk.id 一条、用来判重；这个 jsonl 是全量流水 ——
    同一部剧被投多次、工作台换标题发多篇，全都在这里，一条不丢。
    按 post_url 去重，同一个文件重放不会写重复行。
    """
    path = published_log_path(ledger_path)
    url = rec.get("post_url")
    if not url:
        return
    try:
        seen = set()
        if os.path.exists(path):
            with open(path, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        seen.add(json.loads(line).get("post_url"))
                    except Exception:
                        pass
        if url in seen:
            return
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
            f.flush()
            os.fsync(f.fileno())
    except Exception as e:
        print(f"  写发帖流水失败：{type(e).__name__} {e}")


def normalize_ledger(ledger: dict) -> bool:
    """老台账条目只有 tid/post_url/title/at，补上 status/state，让新旧格式统一。"""
    changed = False
    for k, v in ledger.items():
        if not isinstance(v, dict):
            continue
        if "status" in v:
            continue
        if v.get("post_url"):
            v["status"] = "published"
            v["state"] = "已发帖"
            if not v.get("published_at") and v.get("at"):
                v["published_at"] = v["at"]
                v["published_at_str"] = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(v["at"]))
        else:
            v["status"] = "unknown"
            v["state"] = "无回执"
        changed = True
    return changed


def rebuild_ledger(args) -> int:
    """从工作台自己的发布台账反查，把本地漏记的补回来。

    工作台 published_posts.json 里每条都有 tid / post_url / title / core_name /
    own_pan_url，它是真正执行发布的一方，比本地记录权威。本地台账丢了、
    或者上次轮询被打断没记上，跑这个就能对齐。
    """
    wp = args.workbench_ledger
    if not os.path.exists(wp):
        print(f"找不到工作台台账：{wp}")
        return 0
    try:
        d = json.load(open(wp, encoding="utf-8"))
    except Exception as e:
        print(f"读工作台台账失败：{e}")
        return 0
    recs = d.get("records") if isinstance(d, dict) else d
    if isinstance(recs, dict):
        recs = list(recs.values())
    recs = [r for r in (recs or []) if isinstance(r, dict) and r.get("post_url")]
    print(f"工作台台账 {len(recs)} 条")

    ledger = load_ledger(args.ledger)
    normalize_ledger(ledger)

    rows = pick_rows(args.db, 0, None)
    by_core: dict[str, str] = {}
    for r in rows:
        _t, core = drama_title(r.get("save_fid", ""), r.get("post_text") or "", fallback="")
        if core:
            by_core.setdefault(core, str(r["id"]))
    by_own: dict[str, str] = {}
    for k, v in ledger.items():
        ou = (v.get("own_pan_url") or "").split("?")[0].rstrip("/")
        if ou:
            by_own[ou] = str(k)

    added = 0
    logged = 0
    # 一个 netdisk.id 可能被工作台发成多篇（换标题、换吧），主台账只留最新那条做判重，
    # 其余全部进 tieba_published.jsonl 流水，一条不丢
    best: dict[str, dict] = {}
    by_tid: dict[str, dict] = {}
    by_url: dict[str, dict] = {}
    for r in recs:
        if r.get("tid"):
            by_tid[str(r["tid"])] = r
        if r.get("post_url"):
            by_url[str(r["post_url"]).rstrip("/")] = r

    # 先把本地已记条目的时间戳/标题按 tid 或 post_url 对齐到工作台的真实值
    # （本地手写补录的 at 可能是错的，工作台的 published_at 才是准的）
    for nid, v in list(ledger.items()):
        t = str(v.get("tid") or "")
        u = str(v.get("post_url") or "").rstrip("/")
        r = by_tid.get(t) or by_url.get(u)
        if r:
            best[nid] = r

    log_path = published_log_path(args.ledger)
    for r in recs:
        ou = (r.get("own_pan_url") or "").split("?")[0].rstrip("/")
        core = str(r.get("core_name") or "").strip()
        nid = by_own.get(ou) or by_core.get(core)
        if not nid:
            continue
        before = os.path.getsize(log_path) if os.path.exists(log_path) else 0
        log_published(args.ledger, {
            "netdisk_id": nid,
            "tid": str(r.get("tid") or ""),
            "post_url": r.get("post_url"),
            "title": r.get("title") or "",
            "core_name": core,
            "forum": r.get("forum_name") or "",
            "own_pan_url": r.get("own_pan_url") or "",
            "account": r.get("acc_id") or "",
            "published_at": r.get("published_at"),
            "published_at_str": r.get("published_time_str") or "",
            "source": "workbench_ledger",
        })
        if os.path.exists(log_path) and os.path.getsize(log_path) != before:
            logged += 1
        cur_best = best.get(nid)
        if not cur_best or (r.get("published_at") or 0) > (cur_best.get("published_at") or 0):
            best[nid] = r

    for nid, r in best.items():
        cur = ledger.get(nid) or {}
        core = str(r.get("core_name") or "").strip()
        new = {
            "status": "published",
            "state": cur.get("state") if cur.get("dup_of") else "已发帖（按工作台台账校准）",
            "tid": str(r.get("tid") or cur.get("tid") or ""),
            "post_url": r.get("post_url") or cur.get("post_url"),
            "title": r.get("title") or cur.get("title") or "",
            "core_name": core or cur.get("core_name", ""),
            "forum": r.get("forum_name") or cur.get("forum", ""),
            "own_pan_url": r.get("own_pan_url") or cur.get("own_pan_url", ""),
            "published_at": r.get("published_at") or cur.get("published_at"),
            "published_at_str": r.get("published_time_str") or cur.get("published_at_str"),
        }
        if all(cur.get(k) == v for k, v in new.items()) and "error" not in cur:
            continue
        cur.update(new)
        cur.pop("error", None)
        ledger[nid] = cur
        added += 1
        print(f"  校准 [{nid}] {str(cur.get('title'))[:32]} | {cur.get('published_at_str')} | {cur.get('post_url')}")

    # 同一条帖子被两个 netdisk.id 记到（重复抓取）时，只保留 id 小的那条，
    # 其余标 dup_of，保留痕迹但不重复计数
    seen_url: dict[str, str] = {}
    for nid in sorted((k for k in ledger if k.isdigit()), key=int):
        v = ledger[nid]
        u = str(v.get("post_url") or "").rstrip("/")
        if not u:
            continue
        if u in seen_url:
            if v.get("dup_of") == seen_url[u]:
                continue
            v["dup_of"] = seen_url[u]
            v["state"] = f"与 {seen_url[u]} 同帖（重复抓取），已合并计数"
            print(f"  合并 [{nid}] -> [{seen_url[u]}] {u}")
        else:
            seen_url[u] = nid

    save_ledger(args.ledger, ledger)
    print(f"校准 {added} 条 | 流水新增 {logged} 条 | 台账现有 {len(ledger)} 条")
    print(f"主台账 {args.ledger}\n全量流水 {log_path}")
    return added


def should_send(ledger: dict, nid) -> bool:
    """台账里没有 -> 要发。

    已经记过的一律跳过，包括 pending / unknown —— 那两种表示"可能已经发出去了，
    只是没拿到回执"。宁可漏发一条，也不重复发（重复发会被吧务当刷屏）。
    只有明确 failed 且没拿到 post_url 的，才允许重试。
    """
    e = ledger.get(str(nid))
    if e is None:
        return True
    return e.get("status") == "failed" and not e.get("post_url")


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


def wait_batch(api: str, timeout: int = 3600, interval: int = 15, on_progress=None) -> dict:
    """轮询到 running=false。工作台按条间隔发，条数多时很久，timeout 给够。

    on_progress(st) 每轮都会拿到当前状态 —— 调用方据此把已经出结果的条目
    **立刻**写进台账。这样进程被 Ctrl-C / 关机 / 崩溃打断时，已经发出去的
    帖子不会丢记录，下次重跑也就不会重复发。
    """
    t0 = time.time()
    last = ""
    while True:
        try:
            st = http_json(f"{api.rstrip('/')}/api/publish/batch/status", timeout=60)
        except Exception as e:
            print(f"  [poll] 读状态失败：{type(e).__name__} {e}")
            time.sleep(interval)
            continue
        if on_progress:
            try:
                on_progress(st)
            except Exception as e:
                print(f"  [poll] 落盘失败：{type(e).__name__} {e}")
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

    # ---- 发帖前先落 pending：这批一旦交给工作台，就可能真的发出去了。
    # 进程之后被杀，靠 pending 也能知道"投过、可能已发"，不会重发一遍。
    title2id: dict[str, str] = {}
    batch_ids: list[str] = []
    for i in ready:
        key = (i.get("pan_url") or "").split("?")[0].rstrip("/")
        nid = url2id.get(key)
        if not nid:
            continue
        nid = str(nid)
        title = str(i.get("publish_title") or i.get("title") or "")
        title2id[title] = nid
        batch_ids.append(nid)
        ledger[nid] = {
            "status": "pending",
            "state": "已提交工作台，等回执",
            "title": title,
            "core_name": str(i.get("core_name") or ""),
            "forum": str(i.get("target_forum") or ""),
            "pan_url": key,
            "own_pan_url": str(i.get("own_pan_url") or ""),
            "submitted_at": int(time.time()),
            "submitted_at_str": time.strftime("%Y-%m-%d %H:%M:%S"),
        }
    save_ledger(args.ledger, ledger)
    print(f"  台账已记 {len(batch_ids)} 条 pending（发帖前落盘）")

    res = start_batch(api, ready, cookie, imin, imax, args.headless)
    print("  batch/start ->", json.dumps(res, ensure_ascii=False)[:260])
    if not res.get("success"):
        for nid in batch_ids:
            e = ledger.get(nid) or {}
            if e.get("status") == "pending":
                e.update({"status": "failed", "state": "未起任务", "error": str(res.get("message"))[:200]})
                ledger[nid] = e
        save_ledger(args.ledger, ledger)
        return 0

    def flush(st: dict) -> None:
        """把当前状态里已经出结果的条目立刻写进台账。每轮都调。"""
        changed = False
        # results 的元素是 {id, success, post_url, error, item:{...}}，标题在 item 里
        for r in (st.get("results") or []):
            it = r.get("item") or {}
            title = str(it.get("publish_title") or r.get("title") or it.get("title") or "")
            key = (it.get("pan_url") or "").split("?")[0].rstrip("/")
            nid = url2id.get(key) or title2id.get(title)
            if not nid:
                continue
            nid = str(nid)
            cur = ledger.get(nid) or {}
            post_url = r.get("post_url") or ""
            if r.get("success") and post_url:
                if cur.get("post_url") == post_url:
                    continue
                cur.update({
                    "status": "published",
                    "state": "已发帖",
                    "tid": post_url.rstrip("/").split("/")[-1],
                    "post_url": post_url,
                    "title": title or cur.get("title"),
                    "published_at": int(time.time()),
                    "published_at_str": time.strftime("%Y-%m-%d %H:%M:%S"),
                })
                cur.pop("error", None)
                ledger[nid] = cur
                log_published(args.ledger, {
                    "netdisk_id": nid,
                    "tid": cur.get("tid"),
                    "post_url": post_url,
                    "title": cur.get("title"),
                    "core_name": cur.get("core_name"),
                    "forum": cur.get("forum"),
                    "own_pan_url": cur.get("own_pan_url"),
                    "published_at": cur.get("published_at"),
                    "published_at_str": cur.get("published_at_str"),
                    "source": "bridge",
                })
                changed = True
            elif not r.get("success"):
                err = str(r.get("error") or r.get("short_error") or "")
                if err and cur.get("error") != err:
                    cur.update({"status": "failed", "state": "发帖失败", "error": err[:300]})
                    ledger[nid] = cur
                    changed = True
        if changed:
            save_ledger(args.ledger, ledger)

    st = wait_batch(api, on_progress=flush)
    flush(st)

    # 轮询超时/提前退出时，仍挂 pending 的标记为 unknown —— 不当作已发，也不当作没发
    stuck = 0
    for nid in batch_ids:
        e = ledger.get(nid) or {}
        if e.get("status") == "pending":
            e.update({"status": "unknown", "state": "工作台未回执，需人工核验"})
            ledger[nid] = e
            stuck += 1
    save_ledger(args.ledger, ledger)

    ok = 0
    for r in (st.get("results") or []):
        it = r.get("item") or {}
        title = str(it.get("publish_title") or r.get("title") or it.get("title") or "")
        if r.get("success") and r.get("post_url"):
            ok += 1
            print(f"  🎉 {title[:28]} -> {r['post_url']}")
        else:
            print(f"  ✗ {title[:28]} | {str(r.get('error') or r.get('short_error'))[:100]}")
    if stuck:
        print(f"  ⚠ {stuck} 条未拿到回执（台账记 unknown），去工作台页面核一下再决定是否重发")
    print(f"  本批成功 {ok} / {len(ready)}")
    return ok


# ---------------------------------------------------------------- 主流程

def pid_path(ledger: str) -> str:
    return os.path.join(os.path.dirname(os.path.abspath(ledger)), "tieba_feed.pid")


def baseline_path(ledger: str) -> str:
    """常驻模式的投喂基线（已投到哪个 netdisk_links.id）。

    单独落一个文件而不是塞进 ledger：ledger 的键必须全是数字 id，
    混进非数字键会让 --show-ledger / 判重循环多绕一圈。
    """
    return os.path.join(os.path.dirname(os.path.abspath(ledger)), "tieba_baseline")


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
    ap.add_argument("--reset-baseline", action="store_true",
                    help="把投喂基线重置为当前库内最大 id（只影响 --watch）")
    ap.add_argument("--stop", action="store_true", help="停掉正在跑的 --watch 实例（读 data/tieba_feed.pid）")
    ap.add_argument("--show-ledger", action="store_true", help="打印台账全部记录")
    ap.add_argument("--rebuild-ledger", action="store_true",
                    help="从工作台 published_posts.json 反查，把本地漏记的已发帖补回来")
    ap.add_argument("--workbench-ledger", default=DEFAULT_WB_LEDGER,
                    help="工作台发布台账路径（published_posts.json）")
    args = ap.parse_args(argv)

    if args.reset_ledger and os.path.exists(args.ledger):
        # 不直接删：先留一份带时间戳的副本，误清也能捞回来
        bak = f"{args.ledger}.reset.{time.strftime('%Y%m%d_%H%M%S')}"
        shutil.copyfile(args.ledger, bak)
        os.remove(args.ledger)
        print(f"已清空台账 {args.ledger}（原文件留档 {os.path.basename(bak)}）")

    ids = [int(x) for x in args.ids.split(",") if x.strip().isdigit()] if args.ids else None

    if args.stop:
        return stop_watch(args)

    if args.show_ledger:
        led = load_ledger(args.ledger)
        normalize_ledger(led)
        rows = sorted(led.items(), key=lambda kv: int(kv[0]) if kv[0].isdigit() else 0)
        print(f"台账 {args.ledger} | {len(rows)} 条\n")
        print(f"{'id':>5} {'状态':<10} {'时间':<17} 标题 / 帖子")
        print("-" * 100)
        for k, v in rows:
            st = str(v.get("status") or "?")
            ts = str(v.get("published_at_str") or v.get("submitted_at_str") or "-")[:16]
            print(f"{k:>5} {st:<10} {ts:<17} {str(v.get('title'))[:40]}")
            if v.get("post_url"):
                print(f"{'':>5} {'':<10} {'':<17} {v['post_url']}")
            elif v.get("error"):
                print(f"{'':>5} {'':<10} {'':<17} ERR {str(v['error'])[:60]}")
        return 0

    if args.rebuild_ledger:
        return rebuild_ledger(args)

    if args.watch > 0:
        # 基线：只投「基线之后」新抓到的，避免一启动就把存量 70 多条全转存一遍
        # （工作台盘吃不消，发帖也要排 6 小时）。
        # 基线落盘在 data/tieba_baseline：进程重启、机器重启都沿用它，
        # 否则每次重启都会把停机期间抓到的条目当成存量，永久漏投。
        base_rows = pick_rows(args.db, 0, None)
        cur_max = max((r["id"] for r in base_rows), default=0)
        bfile = baseline_path(args.ledger)
        if args.reset_baseline:
            baseline = cur_max
            print(f"基线已重置为当前最大 id={baseline}")
        else:
            try:
                baseline = int(open(bfile, encoding="ascii").read().strip())
            except Exception:
                baseline = 0
            if baseline <= 0:
                baseline = cur_max
        os.makedirs(os.path.dirname(bfile), exist_ok=True)
        with open(bfile, "w", encoding="ascii") as f:
            f.write(str(baseline))
        backlog = len([r for r in base_rows if str(r["id"]) not in load_ledger(args.ledger)])
        print(f"常驻模式 | 每 {args.watch}s 扫一次 | 基线 id={baseline}（{bfile}）")
        print(f"存量未投 {backlog} 条（不自动补投，要用 --backfill 或直接跑一次不带 --watch 的）")
        pf = pid_path(args.ledger)
        # 已有实例在跑就别再起一个：两个 watch 会同时投同一批，工作台会重复转存
        if os.path.exists(pf):
            try:
                old = int(open(pf).read().strip())
                if old == os.getpid():
                    raise ValueError("own pid")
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
            if normalize_ledger(ledger):
                save_ledger(args.ledger, ledger)
            rows = pick_rows(args.db, 0, ids)
            if args.backfill:
                todo = [r for r in rows if should_send(ledger, r["id"])]
            else:
                todo = [r for r in rows if r["id"] > baseline and should_send(ledger, r["id"])]
            if todo:
                cap = args.watch_max or len(todo)
                todo = todo[:cap]
                print(f"\n[{time.strftime('%H:%M:%S')}] 发现 {len(todo)} 条新百度条目，开始投喂")
                run_once(args.api, todo, args, ledger)
                for r in todo:
                    baseline = max(baseline, r["id"])
                with open(baseline_path(args.ledger), "w", encoding="ascii") as f:
                    f.write(str(baseline))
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
    if normalize_ledger(ledger):
        save_ledger(args.ledger, ledger)
    todo = [r for r in rows if should_send(ledger, r["id"])]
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
