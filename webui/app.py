# -*- coding: utf-8 -*-
"""本地管理页：微博 Cookie 池 + 网盘账号 + 转存试跑。

只监听 127.0.0.1，不对外。启动：

    python webui/app.py                 # 默认 http://127.0.0.1:8791
    python webui/app.py --port 9000
    python run.py web                    # 等价

设计取舍：
  - 不用数据库 ORM、不用前端框架。一个 Flask 文件 + 一个 HTML，改起来快
  - Cookie 不回传完整串给前端，只给尾部 12 位；要改就整条覆盖
  - 每个请求新建连接（SQLite 连接不能跨线程），量很小，不必池化
"""
from __future__ import annotations

import argparse
import json
import logging
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from flask import Flask, jsonify, request, send_file, send_from_directory   # noqa: E402

from src import cfg as C                                        # noqa: E402
from src import netdisk                                         # noqa: E402
from src import quark as quark_mod                              # noqa: E402
from src.cookiepool import CookiePool                          # noqa: E402
from src.weibo import PC_UA, WeiboAuthError, WeiboClient, WeiboError  # noqa: E402
from src.xqueue import XQueue                                    # noqa: E402

import requests                                                 # noqa: E402

log = logging.getLogger("webui")

# 夸克授权是阻塞式的（CLI 起本地服务 + 开浏览器 + 等用户确认），
# 所以放后台线程跑，接口只回 pending，前端轮询 job 状态。
_LOGIN_JOBS: dict[str, dict] = {}
_LOGIN_LOCK = threading.Lock()

app = Flask(__name__, static_folder="static", static_url_path="/static")


# ---------------- 工具 ----------------
def pool() -> CookiePool:
    return CookiePool(C.load()["runtime"]["db"])


def save_cfg(update: dict) -> dict:
    """读 → 深合 → 原子写回。避免并发写坏 config.json。"""
    path = C.CONFIG_PATH
    raw = json.loads(path.read_text(encoding="utf-8"))

    def merge(dst: dict, src: dict) -> None:
        for k, v in src.items():
            if isinstance(v, dict) and isinstance(dst.get(k), dict):
                merge(dst[k], v)
            else:
                dst[k] = v

    merge(raw, update)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(raw, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)
    return raw


def check_cookie(cookie: str, timeout: int = 20) -> tuple[bool, str, dict]:
    """拿这条 Cookie 打一次 profile 接口，判断是不是真能用。"""
    s = requests.Session()
    s.headers.update({
        "User-Agent": PC_UA,
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "zh-CN,zh;q=0.9",
        "X-Requested-With": "XMLHttpRequest",
        "Referer": "https://weibo.com/",
        "Cookie": cookie.strip(),
    })
    try:
        r = s.get("https://weibo.com/ajax/profile/info",
                  params={"uid": "7982893314"}, timeout=timeout)
    except requests.RequestException as e:
        return False, f"网络错误 {type(e).__name__}", {}
    if r.status_code in (418, 432, 403):
        return False, f"HTTP {r.status_code}（风控/失效）", {}
    if "json" not in r.headers.get("content-type", ""):
        return False, "返回 HTML（被跳到登录页，Cookie 已失效）", {}
    try:
        d = r.json()
    except ValueError:
        return False, "JSON 解析失败", {}
    if d.get("ok") == -100:
        return False, "ok=-100（Cookie 失效）", {}
    user = (d.get("data") or {}).get("user") or {}
    if not user:
        return False, f"接口返回异常: {str(d)[:120]}", {}
    return True, f"有效：{user.get('screen_name', '?')} / 粉丝 {user.get('followers_count', 0)}", {
        "screen_name": user.get("screen_name", ""),
        "followers": user.get("followers_count", 0),
        "uid": user.get("idstr", ""),
    }


def _probe_cookie(p: "CookiePool", cid: int, cookie: str) -> dict:
    """体检一条 Cookie 并把"它属于哪个微博账号"落库。

    页面上必须能看出这条 Cookie 登的是谁 —— 不然只显示个 cookie 尾巴，
    会被误读成"被监控账号的 Cookie"。
    """
    good, msg, info = check_cookie(cookie)
    p.mark_checked(cid, good, "" if good else msg, info if good else None)
    return {"id": cid, "ok": good, "msg": msg, "info": info}


def probe_unchecked(p: "CookiePool", limit: int = 5) -> list[dict]:
    """给还没体检过的号补一次，添加完立刻能看到昵称。"""
    rows = p.conn.execute(
        "SELECT id,cookie FROM weibo_cookies WHERE COALESCE(checked_at,0)=0 "
        "ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    out = []
    for r in rows:
        out.append(_probe_cookie(p, r["id"], r["cookie"]))
        time.sleep(0.8)          # 连着打会被限
    return out


# ---------------- 页面 ----------------
@app.get("/")
def index():
    return send_from_directory(app.static_folder, "index.html")


# ---------------- Cookie 池 ----------------
@app.get("/api/pool")
def api_pool_list():
    p = pool()
    try:
        rows = [s.__dict__ for s in p.stats()]
        now = int(time.time())
        # 标记「这条 cookie 登的就是被监控的号」：技术上最稳（自读自），
        # 但该号一旦掉线/改密/被限，整池没有替补，页面要能看出来
        targets = set(C.weibo_uids(C.load()))
        for r in rows:
            r["cooldown_left"] = max(0, r["cooldown_until"] - now)
            r["is_target"] = bool(r.get("account_uid")) and \
                str(r["account_uid"]) in targets
        return jsonify({"ok": True, "items": rows, "count": p.count(),
                        "targets": sorted(targets)})
    finally:
        p.close()


@app.post("/api/pool")
def api_pool_add():
    body = request.get_json(force=True, silent=True) or {}
    text = (body.get("cookie") or body.get("text") or "").strip()
    label = (body.get("label") or "").strip()
    if not text:
        return jsonify({"ok": False, "msg": "没有内容"}), 400
    p = pool()
    try:
        if "\n" in text:
            n, msgs = p.add_many(text, label_prefix=label or "号")
            probes = probe_unchecked(p)
            return jsonify({"ok": True, "added": n, "msgs": msgs,
                            "probes": probes, "count": p.count()})
        good, msg = p.add(text, label)
        probes = probe_unchecked(p) if good else []
        return jsonify({"ok": good, "msg": msg, "added": 1 if good else 0,
                        "probes": probes, "count": p.count()}), (200 if good else 400)
    finally:
        p.close()


@app.delete("/api/pool/<int:cid>")
def api_pool_del(cid: int):
    p = pool()
    try:
        p.remove(cid)
        return jsonify({"ok": True, "count": p.count()})
    finally:
        p.close()


@app.post("/api/pool/<int:cid>/revive")
def api_pool_revive(cid: int):
    p = pool()
    try:
        p.revive(cid)
        return jsonify({"ok": True})
    finally:
        p.close()


@app.post("/api/pool/<int:cid>/disable")
def api_pool_disable(cid: int):
    p = pool()
    try:
        p.disable(cid)
        return jsonify({"ok": True})
    finally:
        p.close()


@app.post("/api/pool/<int:cid>/test")
def api_pool_test(cid: int):
    p = pool()
    try:
        row = p.conn.execute("SELECT cookie FROM weibo_cookies WHERE id=?",
                             (cid,)).fetchone()
        if not row:
            return jsonify({"ok": False, "msg": "记录不存在"}), 404
        good, msg, info = check_cookie(row["cookie"])
        p.mark_checked(cid, good, "" if good else msg, info if good else None)
        return jsonify({"ok": good, "msg": msg, "info": info})
    finally:
        p.close()


@app.post("/api/pool/test-all")
def api_pool_test_all():
    p = pool()
    out = []
    try:
        for st in p.stats():
            row = p.conn.execute("SELECT cookie FROM weibo_cookies WHERE id=?",
                                 (st.id,)).fetchone()
            if not row:
                continue
            good, msg, info = check_cookie(row["cookie"])
            p.mark_checked(st.id, good, "" if good else msg, info if good else None)
            out.append({"id": st.id, "label": st.label, "ok": good, "msg": msg,
                        "info": info})
            time.sleep(0.8)          # 连着打会被限，慢一点
        return jsonify({"ok": True, "items": out, "count": p.count()})
    finally:
        p.close()


# ---------------- 网盘（只做夸克） ----------------
def _fmt_gb(n) -> str:
    try:
        v = float(n or 0) / (1024 ** 3)
    except (TypeError, ValueError):
        return "0G"
    return f"{v / 1024:.1f}T" if v >= 1024 else f"{v:.0f}G"


@app.get("/api/netdisk")
def api_netdisk_status():
    c = C.load()
    n = netdisk.Netdisk(c)
    st = n.status()
    q = st.get("quark") or {}
    if q.get("capacity"):
        q["used_text"] = _fmt_gb(q.get("used"))
        q["capacity_text"] = _fmt_gb(q.get("capacity"))
        q["percent"] = round(float(q.get("used") or 0) / float(q["capacity"]) * 100, 1)
    # 账号列表单独带出去，页面据此渲染多张账号卡（probe=False 快，详情走 /api/quark/accounts）
    st["accounts"] = n.accounts_status(probe=False)
    return jsonify({"ok": True, "status": st})


# ---------------- 夸克多账号 ----------------
def _slug(text: str) -> str:
    """账号 id 只留 ascii，中文别名不行 —— 它会变成目录名，node 命令行传中文路径容易出岔子。"""
    s = "".join(ch for ch in (text or "").lower()
                if ch.isascii() and (ch.isalnum() or ch in "-_"))
    if s:
        return s[:24]
    return f"acc{int(time.time() * 1000) % 1000000}"


@app.get("/api/quark/accounts")
def api_quark_accounts():
    """每个账号探一次真实身份。账号多了这里会慢，页面有 loading。"""
    c = C.load()
    n = netdisk.Netdisk(c)
    items = n.accounts_status(probe=True)
    for it in items:
        if it.get("capacity"):
            it["used_text"] = _fmt_gb(it.get("used"))
            it["capacity_text"] = _fmt_gb(it.get("capacity"))
            it["percent"] = round(float(it.get("used") or 0)
                                  / float(it["capacity"]) * 100, 1)
    return jsonify({"ok": True, "items": items,
                    "active": (c["netdisk"].get("active_account") or "")})


@app.post("/api/quark/accounts")
def api_quark_add():
    """新增一个账号：复制一份 CLI 到独立目录，得到一份干净的空登录态。"""
    body = request.get_json(force=True, silent=True) or {}
    alias = (body.get("alias") or "").strip() or f"账号{int(time.time()) % 1000}"
    c = C.load()
    accs = list(quark_mod.list_accounts(c))
    acc_id = _slug(body.get("id") or alias)
    if any(a.get("id") == acc_id for a in accs):
        acc_id = f"{acc_id}{int(time.time()) % 1000}"
    if len(accs) >= 10:
        return jsonify({"ok": False, "msg": "最多 10 个账号，先删掉不用的"}), 400
    try:
        acc = quark_mod.create_profile(c, acc_id, alias,
                                       source_cli=c["netdisk"].get("quark_cli", ""))
    except Exception as e:
        return jsonify({"ok": False, "msg": f"{type(e).__name__}: {e}"}), 500

    # 老配置里没有 quark_accounts 时，先把现有那个号补进数组，避免它被顶掉
    new_list = [a for a in accs] + [acc]
    save_cfg({"netdisk": {"quark_accounts": new_list,
                          "active_account": c["netdisk"].get("active_account") or
                                            (accs[0]["id"] if accs else acc_id)}})
    return jsonify({"ok": True, "account": acc,
                    "msg": f"已新增「{alias}」，下一步点「登录」授权"})


@app.delete("/api/quark/accounts/<acc_id>")
def api_quark_del(acc_id: str):
    c = C.load()
    accs = quark_mod.list_accounts(c)
    if len(accs) <= 1:
        return jsonify({"ok": False, "msg": "至少保留一个账号"}), 400
    if not any(a.get("id") == acc_id for a in accs):
        return jsonify({"ok": False, "msg": "没有这个账号"}), 404
    rest = [a for a in accs if a.get("id") != acc_id]
    active = c["netdisk"].get("active_account") or ""
    upd = {"quark_accounts": rest}
    if active == acc_id:
        upd["active_account"] = rest[0]["id"]
    save_cfg({"netdisk": upd})
    quark_mod.remove_profile(c, acc_id, purge=True)
    return jsonify({"ok": True, "msg": f"已删除 {acc_id}（副本目录一并清理）"})


@app.post("/api/quark/accounts/<acc_id>/active")
def api_quark_active(acc_id: str):
    c = C.load()
    if not any(a.get("id") == acc_id for a in quark_mod.list_accounts(c)):
        return jsonify({"ok": False, "msg": "没有这个账号"}), 404
    save_cfg({"netdisk": {"active_account": acc_id}})
    return jsonify({"ok": True, "msg": "已设为默认转存账号"})


@app.post("/api/quark/accounts/<acc_id>/test")
def api_quark_acc_test(acc_id: str):
    c = C.load()
    try:
        q = netdisk.Netdisk(c).quark_for(acc_id)
    except Exception as e:
        return jsonify({"ok": False, "msg": str(e)}), 404
    ok, msg = q.available()
    if not ok:
        return jsonify({"ok": False, "msg": msg})
    acc = q.account()
    if not acc.get("ok"):
        return jsonify({"ok": False, "msg": acc.get("msg") or "未授权",
                        "code": acc.get("code")})
    return jsonify({"ok": True,
                    "msg": f"{acc.get('nickname') or '已授权'} · {acc.get('vip') or '普通'}"
                           f" · 已用 {_fmt_gb(acc.get('used'))}/{_fmt_gb(acc.get('capacity'))}",
                    "account": acc})


@app.post("/api/netdisk/test")
def api_netdisk_test():
    """夸克连通性：CLI 在不在 + 当前绑的是哪个号。"""
    body = request.get_json(force=True, silent=True) or {}
    acc_id = (body.get("account") or "").strip() or None
    c = C.load()
    n = netdisk.Netdisk(c)
    q = n.quark_for(acc_id) if acc_id else n.quark
    ok, msg = q.available()
    if not ok:
        return jsonify({"ok": False, "msg": msg})
    acc = q.account()
    if not acc.get("ok"):
        return jsonify({"ok": False, "msg": acc.get("msg") or "未授权",
                        "code": acc.get("code")})
    return jsonify({"ok": True,
                    "msg": f"[{q.alias}] {acc.get('nickname') or '已授权'} · "
                           f"{acc.get('vip') or '普通'}"
                           f" · 已用 {_fmt_gb(acc.get('used'))}/{_fmt_gb(acc.get('capacity'))}"})


@app.post("/api/netdisk/quark/unbind")
def api_quark_unbind():
    """解绑指定账号（不传则当前默认号），保留 CLI，换号第一步。"""
    body = request.get_json(force=True, silent=True) or {}
    acc_id = (body.get("account") or "").strip() or None
    c = C.load()
    n = netdisk.Netdisk(c)
    q = n.quark_for(acc_id) if acc_id else n.quark
    r = q.unbind()
    return jsonify(r)


@app.post("/api/netdisk/quark/login")
def api_quark_login():
    """发起授权。

    - 带 token：同步走授权码直登，几秒内返回；
    - 不带 token：CLI 会起本地授权服务并**自己打开浏览器**，然后阻塞到用户点确认为止，
      所以这里丢到后台线程，接口立刻返回 pending，前端轮询 job 状态。
    """
    body = request.get_json(force=True, silent=True) or {}
    token = (body.get("token") or "").strip()
    acc_id = (body.get("account") or "").strip() or None
    c = C.load()
    n = netdisk.Netdisk(c)
    q = n.quark_for(acc_id) if acc_id else n.quark

    if token:
        r = q.login(token, wait=120)
        if r.get("ok"):
            _remember_nickname(q.account_id, q.account())
            r["account"] = q.account()
            r["account_id"] = q.account_id
        return jsonify(r)

    key = q.account_id
    with _LOGIN_LOCK:
        cur = _LOGIN_JOBS.get(key)
        if cur and cur.get("state") == "running":
            return jsonify({"ok": True, "pending": True, "account_id": key,
                            "msg": "这个账号已经在等授权了，去浏览器里点确认"})
        _LOGIN_JOBS[key] = {"state": "running", "started": int(time.time()),
                            "msg": "等待浏览器授权"}

    def worker() -> None:
        try:
            cc = C.load()
            qq = netdisk.Netdisk(cc).quark_for(key)
            r = qq.login("", wait=300)
            acc = qq.account() if r.get("ok") else {}
            if r.get("ok"):
                _remember_nickname(key, acc)
            with _LOGIN_LOCK:
                _LOGIN_JOBS[key] = {
                    "state": "ok" if r.get("ok") else "fail",
                    "msg": r.get("msg", ""), "account": acc,
                    "ended": int(time.time()),
                }
        except Exception as e:
            with _LOGIN_LOCK:
                _LOGIN_JOBS[key] = {"state": "fail",
                                    "msg": f"{type(e).__name__}: {e}",
                                    "ended": int(time.time())}

    threading.Thread(target=worker, daemon=True).start()
    return jsonify({"ok": True, "pending": True, "account_id": key,
                    "msg": "已发起授权：浏览器会自动弹出夸克授权页，"
                           "用要绑的号登录并点确认，成功后这里会自动刷新"})


def _remember_nickname(acc_id: str, acc: dict) -> None:
    """登录成功后把昵称写回配置，页面上就不用再猜是哪个号。"""
    if not (acc or {}).get("nickname"):
        return
    try:
        c = C.load()
        accs = quark_mod.list_accounts(c)
        for a in accs:
            if a.get("id") == acc_id:
                a["alias"] = acc["nickname"]
        save_cfg({"netdisk": {"quark_accounts": accs}})
    except Exception:
        log.exception("回写账号昵称失败")


@app.get("/api/quark/accounts/<acc_id>/login-job")
def api_quark_login_job(acc_id: str):
    """前端轮询这个：pending 就一直等，ok/fail 就出结果。"""
    with _LOGIN_LOCK:
        job = dict(_LOGIN_JOBS.get(acc_id) or {"state": "idle"})
    return jsonify({"ok": True, "job": job})


@app.get("/api/netdisk/quark/qr")
def api_quark_qr():
    """把 CLI 生成的二维码 PNG 转给页面。只放行图片，不做目录遍历。"""
    p = (request.args.get("path") or "").strip()
    if not p:
        return jsonify({"ok": False, "msg": "缺 path"}), 400
    f = Path(p)
    if f.suffix.lower() not in (".png", ".jpg", ".jpeg") or not f.is_file():
        return jsonify({"ok": False, "msg": "不是可用的二维码文件"}), 404
    return send_file(str(f), mimetype="image/png")


@app.post("/api/netdisk/quark/dir")
def api_quark_dir():
    """设转存目标目录 FID（空 = 根目录）。"""
    body = request.get_json(force=True, silent=True) or {}
    fid = (body.get("fid") or "").strip()
    save_cfg({"netdisk": {"target_dir_fid": fid}})
    return jsonify({"ok": True, "msg": "已保存" if fid else "已改为根目录"})


# ---------------- 监控账号（多 UID） ----------------
# 昵称/粉丝走一次接口拿就够，缓存在内存里，页面刷新不重复打接口
_NAME_CACHE: dict[str, dict] = {}


def _uid_items(c: dict) -> list[dict]:
    out = []
    for uid in C.weibo_uids(c):
        nc = _NAME_CACHE.get(uid) or {}
        out.append({
            "uid": uid,
            "name": nc.get("name", ""),
            "followers": nc.get("followers"),
            "posts": nc.get("posts"),
            "checked_at": nc.get("ts", 0),
            "msg": nc.get("msg", ""),
        })
    return out


@app.get("/api/uids")
def api_uids_list():
    c = C.load()
    items = _uid_items(c)
    return jsonify({"ok": True, "items": items, "count": len(items)})


@app.post("/api/uids")
def api_uids_add():
    """一行一个地加账号，数字 UID / 主页链接 / uid:xxx 都收。"""
    body = request.get_json(force=True, silent=True) or {}
    text = (body.get("text") or body.get("uid") or "").strip()
    if not text:
        return jsonify({"ok": False, "msg": "没有内容"}), 400

    # 每行一条；顺手把逗号、分号也当分隔符，方便贴一串
    parts = [p for p in re.split(r"[\n,;]+", text) if p.strip()]
    cur = C.weibo_uids(C.load())
    added, dup, bad = [], [], []
    for raw in parts:
        u = C.norm_uid(raw)
        if not u:
            bad.append(raw.strip()[:40])
            continue
        if u in cur or u in added:
            dup.append(u)
            continue
        added.append(u)

    if not added:
        msg = "没有新增"
        if dup:
            msg += f"，{len(dup)} 个已存在"
        if bad:
            msg += f"，{len(bad)} 个认不出（要数字 UID 或 weibo.com/u/<uid>）"
        return jsonify({"ok": False, "msg": msg, "added": [], "dup": dup, "bad": bad}), 400

    new = cur + added
    save_cfg({"weibo": {"uids": new, "uid": new[0]}})
    return jsonify({"ok": True, "added": added, "dup": dup, "bad": bad,
                    "count": len(new), "msg": f"已添加 {len(added)} 个账号"})


@app.delete("/api/uids/<uid>")
def api_uids_del(uid: str):
    u = C.norm_uid(uid)
    c = C.load()
    cur = C.weibo_uids(c)
    if u not in cur:
        return jsonify({"ok": False, "msg": "列表里没有这个账号"}), 404
    if len(cur) == 1:
        return jsonify({"ok": False, "msg": "最后一个账号不能删，至少要留一个"}), 400
    rest = [x for x in cur if x != u]
    save_cfg({"weibo": {"uids": rest, "uid": rest[0]}})
    _NAME_CACHE.pop(u, None)
    return jsonify({"ok": True, "count": len(rest)})


@app.post("/api/uids/probe")
def api_uids_probe():
    """读昵称/粉丝/微博数，确认 UID 没填错、号还活着。"""
    body = request.get_json(force=True, silent=True) or {}
    want = C.norm_uid(body.get("uid") or "")
    c = C.load()
    targets = [want] if want else C.weibo_uids(c)
    if not targets:
        return jsonify({"ok": False, "msg": "还没有配置账号"}), 400

    p = pool()
    try:
        pooled = p.count().get("total", 0) > 0
        wb = WeiboClient(cookie="" if pooled else c["weibo"].get("cookie", ""),
                         uid="", min_interval=0.4,
                         pool=p if pooled else None, max_switch=2)
        items = []
        for uid in targets:
            wb.s.headers["Referer"] = f"https://weibo.com/u/{uid}"
            try:
                prof = wb.profile(uid)
            except (WeiboAuthError, WeiboError) as e:
                _NAME_CACHE[uid] = {"name": "", "ts": int(time.time()), "msg": str(e)[:120]}
                items.append({"uid": uid, "ok": False, "msg": str(e)[:120]})
                continue
            if not prof:
                _NAME_CACHE[uid] = {"name": "", "ts": int(time.time()), "msg": "接口没返回用户"}
                items.append({"uid": uid, "ok": False, "msg": "接口没返回用户"})
                continue
            name = prof.get("screen_name", "")
            _NAME_CACHE[uid] = {
                "name": name,
                "followers": prof.get("followers_count"),
                "posts": prof.get("statuses_count"),
                "ts": int(time.time()),
                "msg": "",
            }
            items.append({"uid": uid, "ok": True, "name": name,
                          "followers": prof.get("followers_count")})
            time.sleep(0.6)          # 连着打会被限，慢一点
        return jsonify({"ok": True, "items": items})
    finally:
        p.close()


# ---------------- 转存试跑 ----------------
@app.post("/api/transfer")
def api_transfer():
    body = request.get_json(force=True, silent=True) or {}
    url = (body.get("url") or "").strip()
    code = (body.get("passcode") or "").strip()
    if not url:
        return jsonify({"ok": False, "msg": "缺链接"}), 400
    c = C.load()
    n = netdisk.Netdisk(c)
    t0 = time.time()
    res = n.transfer(url, code, title=(body.get("title") or "").strip())
    res["elapsed"] = round(time.time() - t0, 1)
    return jsonify(res)


# ---------------- 源分享更新监听 ----------------
@app.get("/api/share-watch")
def api_share_watch_get():
    """快照 + 事件 + 当前配置。files_json 体积大且前端用不上，不回传。"""
    from src.store import Store
    c = C.load()
    s = Store(c["runtime"]["db"])
    try:
        snaps = []
        for r in s.share_snapshots(80):
            d = dict(r)
            d.pop("files_json", None)
            snaps.append(d)
        events = []
        for r in s.share_events(40):
            d = dict(r)
            d.pop("files_json", None)
            events.append(d)
        total = s.conn.execute(
            "SELECT COUNT(DISTINCT url) FROM netdisk_links WHERE provider='quark'"
        ).fetchone()[0]
        return jsonify({
            "ok": True,
            "snapshots": snaps,
            "events": events,
            "total_links": total,
            "config": c.get("share_watch") or {},
            "last_scan": int(s.get_kv("share_watch_last", "0") or 0),
        })
    finally:
        s.close()


@app.post("/api/share-watch/scan")
def api_share_watch_scan():
    """立即扫一遍。apply=true 会把新增文件补进上次转存目录并重发分享。"""
    from src.pkwatch import apply_events_any, make_watcher
    from src.store import Store
    body = request.get_json(force=True, silent=True) or {}
    c = C.load()
    s = Store(c["runtime"]["db"])
    try:
        w = make_watcher(c, s)
        url = (body.get("url") or "").strip()
        limit = max(1, min(50, int(body.get("limit") or 10)))
        t0 = time.time()
        events = w.scan(limit=limit, urls=[url] if url else None)
        if body.get("apply"):
            apply_events_any(w, s, events)
        s.set_kv("share_watch_last", str(int(time.time())))
        return jsonify({"ok": True, "events": events,
                        "elapsed": round(time.time() - t0, 1)})
    except Exception as e:                      # CLI 崩了别把页面打成 500 白屏
        log.exception("分享更新扫描失败")
        return jsonify({"ok": False, "msg": f"{type(e).__name__}: {e}"}), 200
    finally:
        s.close()


@app.post("/api/share-watch/config")
def api_share_watch_config():
    body = request.get_json(force=True, silent=True) or {}
    upd = {}
    for k in ("enabled", "auto_apply"):
        if k in body:
            upd[k] = bool(body[k])
    for k in ("interval_minutes", "max_per_round", "depth"):
        if k in body:
            try:
                upd[k] = max(1, int(body[k]))
            except (TypeError, ValueError):
                return jsonify({"ok": False, "msg": f"{k} 不是数字"}), 400
    save_cfg({"share_watch": upd})
    return jsonify({"ok": True})


# ---------------- X 浏览器桥接（油猴脚本取任务 / 回执） ----------------
# 脚本跑在 x.com 页面里，跨域调本机接口，所以这几个路由必须放开 CORS。
# 只监听 127.0.0.1，且只暴露「读任务 / 取图 / 写回执」，不读任何凭证。
def _xq() -> "XQueue":
    return XQueue(C.load()["runtime"]["db"])


@app.after_request
def _xq_cors(resp):
    if request.path.startswith("/api/xq/"):
        resp.headers["Access-Control-Allow-Origin"] = "*"
        resp.headers["Access-Control-Allow-Headers"] = "Content-Type"
        resp.headers["Access-Control-Allow-Methods"] = "GET,POST,OPTIONS"
        resp.headers["Cache-Control"] = "no-store"
    return resp


@app.route("/api/xq/<path:_p>", methods=["OPTIONS"])
def api_xq_preflight(_p):
    return ("", 204)


@app.get("/api/xq/next")
def api_xq_next():
    """脚本轮询：有任务就 claim 走并返回，没有就回 job=null。

    节流挡在这里而不是脚本里：脚本只是轮询，服务端不给 job 它就什么都不做。
    x.browser.auto_post=false 时只回心跳、一条都不发（只有「停止任务」会关闸）。
    """
    q = _xq()
    try:
        q.beat()
        cfg = C.load()
        # x.enabled=false：整条 X 线停用。优先级高于 auto_post —— 界面点「开始任务」
        # 会把 auto_post 强制打开，但这里仍然一条都不派，避免旧队列被翻出来发。
        if not (cfg.get("x") or {}).get("enabled", True):
            return jsonify({"ok": True, "job": None, "hold": "X 发帖已停用（x.enabled=false）",
                            "stats": q.stats()})
        b = (cfg.get("x") or {}).get("browser") or {}
        if not b.get("auto_post", True):
            return jsonify({"ok": True, "job": None, "hold": "auto_post 已关闭",
                            "stats": q.stats()})
        ok, why = q.throttle(int(b.get("min_interval_sec", 180) or 0),
                             int(b.get("daily_max", 20) or 0),
                             int(b.get("max_interval_sec", 0) or 0))
        if not ok:
            log.info("节流中，暂不发任务：%s", why)
            return jsonify({"ok": True, "job": None, "hold": why, "stats": q.stats()})
        job = q.claim()
        if not job:
            return jsonify({"ok": True, "job": None, "stats": q.stats()})
        base = request.host_url.rstrip("/")
        job["image_urls"] = [f"{base}/api/xq/image/{job['id']}/{i}"
                             for i in range(len(job["images"]))]
        return jsonify({"ok": True, "job": job})
    finally:
        q.close()


@app.get("/api/xq/image/<int:job_id>/<int:idx>")
def api_xq_image(job_id: int, idx: int):
    """按任务里登记的路径取图。路径来自本机 pipeline，不接受外部传入。"""
    q = _xq()
    try:
        job = q.get(job_id)
    finally:
        q.close()
    if not job:
        return jsonify({"ok": False, "msg": "任务不存在"}), 404
    imgs = job.get("images") or []
    if idx < 0 or idx >= len(imgs):
        return jsonify({"ok": False, "msg": "图序号越界"}), 404
    p = Path(imgs[idx])
    if not p.is_file():
        return jsonify({"ok": False, "msg": "图文件不在了"}), 404
    return send_file(str(p), mimetype="image/jpeg")


@app.post("/api/xq/finish")
def api_xq_finish():
    body = request.get_json(force=True, silent=True) or {}
    try:
        jid = int(body.get("id"))
    except (TypeError, ValueError):
        return jsonify({"ok": False, "msg": "缺 id"}), 400
    q = _xq()
    try:
        q.finish(jid, bool(body.get("ok")), body.get("url") or "", body.get("error") or "")
        return jsonify({"ok": True})
    finally:
        q.close()


@app.get("/api/xq/stats")
def api_xq_stats():
    q = _xq()
    try:
        return jsonify({"ok": True, "stats": q.stats(), "recent": q.recent(8)})
    finally:
        q.close()


@app.get("/api/xq/list")
def api_xq_list():
    """发帖队列全量记录：状态统计 + 最近 N 条，供管理页「发帖队列」页签显示。"""
    n = min(500, max(1, int(request.args.get("limit", 100))))
    off = max(0, int(request.args.get("offset", 0)))
    q = _xq()
    try:
        # 多取一条判断是否还有下一页，前端往下拖时继续加载，不用分页按钮
        rows = q.recent(n + 1, off)
        return jsonify({"ok": True, "stats": q.stats(), "jobs": rows[:n],
                        "has_more": len(rows) > n, "offset": off + len(rows[:n])})
    finally:
        q.close()


# ---------------- 一键开始任务 ----------------
@app.post("/api/task/start")
def api_task_start():
    """把微博主页/UID 加入监控，确保 watch 在跑，并立刻抓一轮。

     immediate 靠写 run_now.flag：watch 休眠时每秒检查一次，看到就跳过剩余等待。
     这样同一时刻只有一个进程在处理，不会和管理页另起的一次性进程抢同一个 mid。
    """
    body = request.get_json(silent=True) or {}
    raw = body.get("url") or body.get("uid") or ""
    uid = C.norm_uid(raw)
    if not uid:
        return jsonify({"ok": False,
                        "msg": "没从这段内容里识别出数字 UID，请粘贴 weibo.com/u/数字 的主页链接"}), 400

    cfg = C.load()
    uids = C.weibo_uids(cfg)
    added = uid not in uids
    upd: dict = {"weibo": {"uids": uids + [uid]}}
    # 记住这次任务：重启后管理页预填、watch 自动恢复执行
    upd["runtime"] = {"last_task": {"url": str(raw).strip(), "uid": uid,
                                    "at": int(time.time())}}
    # 开始任务即自动发 X：不再有手动开关，点开始就开闸
    # 例外：x.enabled=false（只抓取、发布交给贴吧）时不开闸
    if (cfg.get("x") or {}).get("enabled", True):
        upd["x"] = {"browser": {"auto_post": True}}
    save_cfg(upd)
    log.info("任务控制：开始 UID=%s（%s），已记住本次任务，自动发帖已开", uid,
             "新增监控" if added else "已在监控列表")

    # 幂等：已在跑就跳过，不会起第二个 watcher
    try:
        ps1 = ROOT / "tools" / "start_bg.ps1"
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        r = subprocess.run(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
             "-File", str(ps1), "-Target", "watch"],
            capture_output=True, text=True, timeout=30, creationflags=flags)
        watch = (r.stdout or "").strip() or (r.stderr or "").strip() or "watch 已就绪"
    except Exception as e:
        watch = f"watch 启动检查失败：{e}"

    try:
        wake = C.data_root(C.load()) / "run_now.flag"
        wake.parent.mkdir(parents=True, exist_ok=True)
        wake.write_text(str(int(time.time())), encoding="utf-8")
    except Exception as e:
        return jsonify({"ok": False, "msg": f"已加入监控，但唤醒失败：{e}"}), 500

    return jsonify({"ok": True, "uid": uid, "added": added,
                    "watch": watch,
                    "msg": f"已开始：UID {uid}，{'新增监控账号' if added else '账号已在监控列表'}，马上抓一轮"})


@app.post("/api/task/stop")
def api_task_stop():
    """停止抓取并关掉发帖闸；队列里的任务一条都不删，恢复后接着发。"""
    try:
        ps1 = ROOT / "tools" / "stop_watch.ps1"
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        r = subprocess.run(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(ps1)],
            capture_output=True, text=True, timeout=30, creationflags=flags)
        watch = (r.stdout or "").strip() or (r.stderr or "").strip() or "watch 已停止"
    except Exception as e:
        watch = f"停止 watch 失败：{e}"

    # 闸关掉：脚本再轮询也拿不到新 job。已 claimed 的那一条放回去，恢复后按顺序重发。
    save_cfg({"x": {"browser": {"auto_post": False}}})
    q = _xq()
    try:
        released = q.release_all()
        stats = q.stats()
    finally:
        q.close()
    log.info("任务控制：停止抓取；auto_post=false；队列保留（释放已取走 %d 条）", released)
    return jsonify({"ok": True, "watch": watch, "released": released, "stats": stats,
                    "msg": "已停止抓取与发帖；队列任务保留，恢复后按 3~5 分钟节奏继续"})


@app.get("/api/task/log")
def api_task_log():
    """把运行日志尾部给页面显示，不用去 D 盘翻文件。"""
    n = min(300, max(20, int(request.args.get("lines", 100))))
    path = Path(C.load()["runtime"]["log"])
    if not path.exists():
        return jsonify({"ok": True, "path": str(path), "lines": ["（日志文件还没生成）"]})
    try:
        # 从尾部读，避免日志涨大后每次都整文件读进内存
        with path.open("rb") as f:
            f.seek(0, 2)
            size = f.tell()
            f.seek(max(0, size - 200_000))
            chunk = f.read().decode("utf-8", errors="replace")
        lines = chunk.splitlines()[-n:]
    except Exception as e:
        return jsonify({"ok": False, "msg": str(e)}), 500
    return jsonify({"ok": True, "path": str(path), "lines": lines})


# ---------------- 概要 ----------------
@app.get("/api/config")
def api_config_get():
    c = C.load()
    w = c.get("weibo", {})
    uids = C.weibo_uids(c)
    return jsonify({"ok": True, "data": {
        "uid": w.get("uid", ""),
        "uids": uids,
        "uid_count": len(uids),
        "min_interval": w.get("min_interval", 1.2),
        "max_pages": w.get("max_pages", 3),
        "max_parse": w.get("max_parse", 30),
        "max_age_minutes": w.get("max_age_minutes", 10),
        "poll_interval": c["runtime"].get("poll_interval", 120),
        "last_task": c["runtime"].get("last_task") or {},
        "auto_resume_last_task": c["runtime"].get("auto_resume_last_task", True),
        "remove_watermark": c["media"].get("remove_watermark", False),
        "auto_transfer": c["netdisk"].get("auto_transfer", True),
        "dry_run": c["runtime"].get("dry_run", False),
        "template": c["x"].get("template", ""),
        "auto_post": bool(c["x"].get("browser", {}).get("auto_post", True)),
        "x_min_interval_sec": int(c["x"].get("browser", {}).get("min_interval_sec", 180) or 0),
        "x_max_interval_sec": int(c["x"].get("browser", {}).get("max_interval_sec", 0) or 0),
        "x_daily_max": int(c["x"].get("browser", {}).get("daily_max", 10) or 0),
        "has_x_cookie": bool((c["x"].get("cookie_mode") or {}).get("auth_token")),
        "has_x_oauth": bool((c["x"].get("oauth1_mode") or {}).get("consumer_key")),
        # 数据落点：库 / 日志 / 图片全在这里，用户可据此确认没写 C 盘
        "data_root": str(C.data_root(c)),
        "db_path": c["runtime"].get("db", ""),
        "media_dir": c["media"].get("dir", ""),
    }})


@app.post("/api/config")
def api_config_set():
    body = request.get_json(force=True, silent=True) or {}
    upd: dict = {}
    if "uids" in body and isinstance(body["uids"], list):
        # 整表覆盖（含排序、删除），逐条归一后去重
        clean: list[str] = []
        for raw in body["uids"]:
            u = C.norm_uid(raw)
            if u and u not in clean:
                clean.append(u)
        if not clean:
            return jsonify({"ok": False, "msg": "至少要留一个账号"}), 400
        upd.setdefault("weibo", {})["uids"] = clean
        upd["weibo"]["uid"] = clean[0]
    elif "uid" in body:
        uid = C.norm_uid(body["uid"])
        if not uid:
            return jsonify({"ok": False, "msg": "UID 只能是数字"}), 400
        upd.setdefault("weibo", {})["uids"] = [uid]
        upd["weibo"]["uid"] = uid
    for key in ("max_pages", "max_parse"):
        if key in body:
            upd.setdefault("weibo", {})[key] = max(1, int(float(body[key])))
    if "min_interval" in body:
        # 请求间隔允许小数，压到 0.5 以下基本等于自我风控
        upd.setdefault("weibo", {})["min_interval"] = max(0.5, float(body["min_interval"]))
    if "max_age_minutes" in body:
        # 抓取时间窗：只抓「现在 - N 分钟」之后发布的微博，窗口外一律不抓不入库
        v = float(body["max_age_minutes"])
        upd.setdefault("weibo", {})["max_age_minutes"] = max(1.0, v) if v > 0 else 0
    if "bootstrap_max_posts" in body:
        # 已停用（时间窗取代了「首次只取 N 条」），保留只为兼容旧前端
        upd.setdefault("weibo", {})["bootstrap_max_posts"] = max(1, int(float(body["bootstrap_max_posts"])))
    if "max_new_per_round" in body:
        # 已停用（窗口内新帖全处理），保留只为兼容旧配置写入
        upd.setdefault("weibo", {})["max_new_per_round"] = max(1, int(float(body["max_new_per_round"])))
    if "poll_interval" in body:
        upd.setdefault("runtime", {})["poll_interval"] = max(60, int(float(body["poll_interval"])))
    if "auto_resume_last_task" in body:
        upd.setdefault("runtime", {})["auto_resume_last_task"] = bool(body["auto_resume_last_task"])
    # X 发帖间隔：服务端节流，两条之间随机隔 min~max 秒；max=0 表示固定 min
    xkeys = ("auto_post", "x_min_interval_sec", "x_max_interval_sec", "x_daily_max")
    xb = upd.setdefault("x", {}).setdefault("browser", {}) if any(k in body for k in xkeys) else {}
    if "auto_post" in body:
        xb["auto_post"] = bool(body["auto_post"])
    if "x_min_interval_sec" in body:
        xb["min_interval_sec"] = max(0, int(float(body["x_min_interval_sec"])))
    if "x_max_interval_sec" in body:
        xb["max_interval_sec"] = max(0, int(float(body["x_max_interval_sec"])))
    if "x_daily_max" in body:
        xb["daily_max"] = max(0, int(float(body["x_daily_max"])))
    if xb:
        lo, hi = int(xb.get("min_interval_sec", 0)), int(xb.get("max_interval_sec", 0))
        if hi and hi < lo:
            return jsonify({"ok": False, "msg": "最大间隔不能小于最小间隔"}), 400
    if "remove_watermark" in body:
        upd.setdefault("media", {})["remove_watermark"] = bool(body["remove_watermark"])
    if "auto_transfer" in body:
        upd.setdefault("netdisk", {})["auto_transfer"] = bool(body["auto_transfer"])
    if not upd:
        return jsonify({"ok": False, "msg": "没有要更新的字段"}), 400
    save_cfg(upd)
    return jsonify({"ok": True, "msg": "已保存"})


@app.post("/api/crawl-test")
def api_crawl_test():
    """逐个账号抓一页，验证 UID + Cookie 组合能不能出数据。"""
    c = C.load()
    uids = C.weibo_uids(c)
    body = request.get_json(force=True, silent=True) or {}
    one = C.norm_uid(body.get("uid") or "")
    if one:
        uids = [one]
    if not uids:
        return jsonify({"ok": False, "msg": "还没有配置账号"}), 400

    p = pool()
    try:
        pooled = p.count().get("total", 0) > 0
        wb = WeiboClient(cookie="" if pooled else c["weibo"].get("cookie", ""),
                         uid="", min_interval=0.5,
                         pool=p if pooled else None, max_switch=2)
        accounts, total = [], 0
        t0 = time.time()
        for uid in uids:
            wb.s.headers["Referer"] = f"https://weibo.com/u/{uid}"
            try:
                prof = wb.profile(uid)
                rows = wb.timeline_page(uid, 1)
            except (WeiboAuthError, WeiboError) as e:
                accounts.append({"uid": uid, "ok": False, "msg": str(e)[:160]})
                continue
            except Exception as e:
                accounts.append({"uid": uid, "ok": False,
                                 "msg": f"{type(e).__name__}: {e}"[:160]})
                continue
            total += len(rows)
            if not prof:
                accounts.append({"uid": uid, "ok": False,
                                 "msg": "接口没返回用户（UID 不存在或已注销）"})
                continue
            name = prof.get("screen_name", "?")
            _NAME_CACHE[uid] = {"name": name, "followers": prof.get("followers_count"),
                                "posts": prof.get("statuses_count"),
                                "ts": int(time.time()), "msg": ""}
            accounts.append({
                "uid": uid, "ok": True,
                "name": name,
                "followers": prof.get("followers_count", 0),
                "count": len(rows),
                "sample": [{"mid": r.get("mid"),
                            "text": (r.get("text_raw") or "")[:50],
                            "pics": len(r.get("pic_ids") or [])} for r in rows[:3]],
            })
        good = [a for a in accounts if a.get("ok")]
        return jsonify({
            "ok": bool(good),
            "msg": f"{len(good)}/{len(accounts)} 个账号可用，本页共 {total} 条 / "
                   f"{time.time() - t0:.1f}s",
            "accounts": accounts,
        })
    finally:
        p.close()


@app.post("/api/xq/clear")
def api_xq_clear():
    """清空发布记录并重置未发出帖子的判重，供从头重新测试。"""
    body = request.get_json(silent=True) or {}
    if not body.get("confirm"):
        return jsonify({"ok": False, "msg": "需要 confirm=true"}), 400
    q = _xq()
    try:
        n = q.clear(keep_done=False)
    finally:
        q.close()
    # x_jobs 和 posts 是两套判重：只清 x_jobs，窗口内的帖子仍会被 posts.seen()
    # 判为「已处理过」而跳过。这里连带重置未发出帖子的判重，重测才会重新抓。
    from src.store import Store
    c = C.load()
    s = Store(c["runtime"]["db"])
    try:
        reset = s.reset_unsent_for_retest()
    finally:
        s.close()
    log.info("任务控制：清空 X 发布记录 %d 条，重置未发出帖子判重 %d 条", n, reset)
    return jsonify({"ok": True, "deleted": n, "reset_posts": reset,
                    "msg": f"已清空 {n} 条发布记录，重置 {reset} 条抓取判重，下一轮会重新抓取"})


def _auto_resume_watch() -> None:
    """管理页启动时恢复上次任务：确保 UID 在监控列表、watch 在跑、立即抓一轮。"""
    try:
        c = C.load()
        if not c["runtime"].get("auto_resume_last_task", True):
            return
        last = c["runtime"].get("last_task") or {}
        uid = C.norm_uid(last.get("uid") or last.get("url") or "")
        if not uid:
            return
        uids = C.weibo_uids(c)
        # 恢复上次任务时同样自动开闸，「开始即自动发」，无需另点开关
        # x.enabled=false 时只恢复抓取，不开闸
        gate = {"x": {"browser": {"auto_post": True}}} if (c.get("x") or {}).get("enabled", True) else {}
        if uid not in uids:
            save_cfg({"weibo": {"uids": uids + [uid]}, **gate})
        elif gate:
            save_cfg(gate)
        ps1 = ROOT / "tools" / "start_bg.ps1"
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        r = subprocess.run(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
             "-File", str(ps1), "-Target", "watch"],
            capture_output=True, text=True, timeout=30, creationflags=flags)
        out = (r.stdout or "").strip()
        # 刚起的 watch 本来第一圈就是立即抓；只有它本来就在跑（休眠中）才需要唤醒
        if "already-running" in out:
            wake = C.data_root(C.load()) / "run_now.flag"
            wake.parent.mkdir(parents=True, exist_ok=True)
            wake.write_text(str(int(time.time())), encoding="utf-8")
        log.info("重启自动恢复上次任务：UID=%s（%s）", uid, out or "watch 已就绪")
    except Exception as e:
        log.warning("自动恢复上次任务失败：%s", e)


_auto_resume_watch()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="")
    ap.add_argument("--port", type=int, default=0)
    a = ap.parse_args()
    c = C.load()
    w = c.get("webui", {})
    host = a.host or w.get("host", "127.0.0.1")
    port = a.port or int(w.get("port", 8791))
    print(f"\n  管理页  http://{host}:{port}\n  数据库  {c['runtime']['db']}\n"
          f"  停止    Ctrl+C\n", flush=True)
    app.run(host=host, port=port, debug=False, threaded=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
