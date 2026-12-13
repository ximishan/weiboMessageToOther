# -*- coding: utf-8 -*-
"""网盘管家桥接版的「源分享更新监听 + 增量补转」。

和 sharewatch（夸克 CLI 版）干的是同一件事，区别在通道：
    sharewatch  —— 夸克官方 CLI，一次一个 node 进程，只能夸克
    本模块      —— 走网盘管家适配器，夸克 / 百度 / 迅雷都能扫

为什么桥接版更省事：网盘管家的 share_inspect(top_only=False) 一次调用
就把整棵分享树摊平返回（带 pdir_fid），不用像 CLI 那样一层目录起一个进程。
30 个文件的分享，CLI 要 3~4 次进程，桥接 1 次。

增量补转用 transfer_items(url, pwd, 目标目录, fids)：
只把新出现的条目转进**上次那个目录**，不会在网盘里堆一排同名副本
（整条重转的坑之前踩过）。

上次转存目录记在 netdisk_links.save_fid —— 桥接模式下这里存的是
网盘内绝对路径（CLI 模式存的是 fid，两边互不干扰）。
"""
from __future__ import annotations

import hashlib
import logging
import time

from .pk import PkBridge, PkError

log = logging.getLogger("pkwatch")

PANS = ("quark", "baidu", "xunlei")

# 分享不可用的关键词（各盘报错文案不同，统一按字面判）
DEAD_HINTS = ("失效", "不存在", "已删除", "取消分享")

# 账号问题不算链接失效 —— 判成 dead 会把快照标死、后面一直不再重试，
# 而实际上重新登录就好了。单独归成 auth，页面上能看出是「要登录」不是「博主删了」。
AUTH_HINTS = ("登录", "验证", "凭证", "续期", "授权", "sso", "oauth", "cookie")


class PkWatcher:
    def __init__(self, cfg: dict, store, pk: PkBridge):
        self.cfg = cfg
        self.store = store
        self.pk = pk
        sw = (cfg.get("share_watch") or {})
        self.throttle = float(sw.get("throttle", 1.0))

    # ---------------- 库里有哪些源链接 ----------------
    def links(self, limit: int = 20, urls: list[str] | None = None):
        sql = ("SELECT url, MIN(mid) mid, MAX(passcode) passcode, "
               "MAX(status) status, MAX(transfer_url) transfer_url, "
               "MAX(save_fid) save_path, MAX(provider) provider "
               f"FROM netdisk_links WHERE provider IN ({','.join('?' * len(PANS))})")
        args: list = list(PANS)
        if urls:
            sql += f" AND url IN ({','.join('?' * len(urls))})"
            args.extend(urls)
        sql += " GROUP BY url ORDER BY MAX(updated_at) DESC LIMIT ?"
        args.append(limit)
        return self.store.conn.execute(sql, tuple(args)).fetchall()

    # ---------------- 单条快照 ----------------
    def snapshot(self, url: str, pwd: str = "", pan: str = "quark") -> dict:
        snap = {"url": url, "ok": False, "status": "error", "msg": "",
                "title": "", "files": [], "fingerprint": "",
                "file_count": 0, "total_size": 0}
        try:
            items = self.pk.inspect(pan, url, pwd, top_only=False)
        except PkError as e:
            msg = str(e)
            low = msg.lower()
            snap["msg"] = msg
            if any(h in msg for h in DEAD_HINTS):
                snap["status"] = "dead"
            elif any(h in low for h in AUTH_HINTS):
                snap["status"] = "auth"
            else:
                snap["status"] = "error"
            return snap

        # 用 pdir_fid 把摊平的清单拼回路径
        by_fid = {it["fid"]: it for it in items if it.get("fid")}
        files = []
        total = 0
        for it in items:
            parts = [it["name"]]
            p = it.get("pdir_fid") or "0"
            guard = 0
            while p and p != "0" and p in by_fid and guard < 20:
                parent = by_fid[p]
                parts.append(parent["name"])
                p = parent.get("pdir_fid") or "0"
                guard += 1
            path = "/".join(reversed(parts))
            files.append({"path": path, "fid": it["fid"], "dir": it["isdir"],
                          "size": it["size"], "name": it["name"],
                          "pdir_fid": it.get("pdir_fid") or ""})
            if not it["isdir"]:
                total += it["size"]

        snap.update({
            "ok": True, "status": "ok", "msg": "",
            "files": files,
            "file_count": sum(1 for f in files if not f["dir"]),
            "total_size": total,
            "title": (files[0]["name"] if files else ""),
        })
        snap["fingerprint"] = self._fingerprint(files)
        return snap

    @staticmethod
    def _fingerprint(files: list[dict]) -> str:
        parts = []
        for f in sorted(files, key=lambda x: x["path"]):
            parts.append(f"{f['path']}|{int(f['dir'])}|{f['size']}|{f['fid']}")
        return hashlib.sha1("\n".join(parts).encode("utf-8")).hexdigest()[:32]

    # ---------------- 差集 ----------------
    @staticmethod
    def _diff(prev: list[dict], now: list[dict]) -> list[dict]:
        pm = {p.get("path"): p for p in prev}
        out = []
        for f in now:
            p = pm.get(f["path"])
            if p is None:
                out.append({"name": f"新增 {f['path']}", "path": f["path"],
                            "fid": f["fid"], "size": f["size"], "kind": "new"})
            elif int(p.get("size") or 0) != f["size"]:
                out.append({"name": f"变更 {f['path']}", "path": f["path"],
                            "fid": f["fid"], "size": f["size"], "kind": "changed"})
        nm = {f["path"] for f in now}
        for path in pm:
            if path not in nm:
                out.append({"name": f"移除 {path}", "path": path, "fid": "",
                            "size": 0, "kind": "removed"})
        return out

    # ---------------- 扫描 ----------------
    def scan(self, limit: int = 20, urls: list[str] | None = None,
             throttle: float | None = None) -> list[dict]:
        gap = self.throttle if throttle is None else throttle
        events = []
        for row in self.links(limit=limit, urls=urls):
            url = row["url"]
            pan = row["provider"] or "quark"
            old = self.store.get_snapshot(url)
            snap = self.snapshot(url, row["passcode"] or "", pan)

            if not snap["ok"]:
                self.store.upsert_snapshot(
                    url, mid=row["mid"],
                    title=(old["title"] if old else ""),
                    fingerprint=(old["fingerprint"] if old else ""),
                    file_count=(old["file_count"] if old else 0),
                    total_size=(old["total_size"] if old else 0),
                    status=snap["status"], msg=snap["msg"])
                kind = snap["status"] if (not old or old["status"] != snap["status"]) \
                    else "unchanged"
                if kind != "unchanged":
                    self.store.add_share_event(url, row["mid"], kind, snap["msg"])
                    log.warning("分享不可用（%s）：%s", pan, snap["msg"])
                events.append({"url": url, "mid": row["mid"], "kind": kind,
                               "detail": snap["msg"], "files": [], "pan": pan})
                if gap:
                    time.sleep(gap)
                continue

            import json as _json
            prev = []
            if old and old["files_json"]:
                try:
                    prev = _json.loads(old["files_json"])
                except ValueError:
                    prev = []

            if not old:
                kind, detail, files = "baseline", f"首次建档：{snap['title']}", []
            elif old["fingerprint"] != snap["fingerprint"]:
                files = self._diff(prev, snap["files"])
                kind = "updated"
                detail = (f"{snap['title']}：{len(files)} 项变化" if files
                          else f"{snap['title']}：内容指纹变化")
            else:
                kind, detail, files = "unchanged", "", []

            self.store.upsert_snapshot(
                url, mid=row["mid"], title=snap["title"],
                fingerprint=snap["fingerprint"], file_count=snap["file_count"],
                total_size=snap["total_size"], share_updated_at=0,
                status="ok", msg="", files=snap["files"])
            if kind in ("baseline", "updated"):
                self.store.add_share_event(url, row["mid"], kind, detail, files=files)
                log.info("分享%s：%s（%s）",
                         "建档" if kind == "baseline" else "有更新", url, detail)
            events.append({"url": url, "mid": row["mid"], "kind": kind,
                           "detail": detail, "files": files, "pan": pan,
                           "title": snap["title"],
                           "save_path": row["save_path"] or "",
                           "transfer_url": row["transfer_url"] or "",
                           "passcode": row["passcode"] or ""})
            if gap:
                time.sleep(gap)
        return events

    # ---------------- 增量补转 ----------------
    def apply_update(self, ev: dict) -> dict:
        """把新增条目补进上次转存目录，然后重发我方分享链接。

        只补「新增」：变更/移除不重转，否则网盘里会堆同名副本。
        """
        news = [f for f in (ev.get("files") or []) if f.get("kind") == "new"]
        if not news:
            return {"ok": False, "msg": "没有新增文件，不用补转", "files": [],
                    "no_update": True}
        pan = ev.get("pan") or "quark"
        url = ev["url"]
        pwd = ev.get("passcode") or ""
        target = (ev.get("save_path") or "").strip() or self.pk.target_dir

        fids = [f["fid"] for f in news if f.get("fid")]
        if not fids:
            return {"ok": False, "msg": "新增项没有 fid，无法补转", "files": news}

        r = self.pk.transfer_items(pan, url, pwd, fids, target_dir=target)
        if not r.get("ok") and "没找到" in (r.get("msg") or ""):
            # 上次那个目录被手动删了 / 换过盘：建出来再补一次，别让整轮白跑
            mk = self.pk.mkdir(pan, target)
            if mk.get("ok"):
                r = self.pk.transfer_items(pan, url, pwd, fids, target_dir=target)
        if not r.get("ok"):
            return {"ok": False, "msg": r.get("msg") or "增量转存失败", "files": news}

        out = {"ok": True, "files": news, "save_path": target,
               "share_url": "", "passcode": "", "msg": f"已补转 {len(fids)} 项"}
        # 目录里东西变了，之前那条分享链接的内容就过期了，重发一条
        if target and target != "/":
            sh = self.pk.share_path(pan, target, title=target.rsplit("/", 1)[-1])
            if sh.get("ok"):
                out["share_url"] = sh["share_url"]
                out["passcode"] = sh.get("passcode", "")
            else:
                out["msg"] += f"；重发分享失败：{sh.get('msg')}"
        return out


def apply_events(watcher: PkWatcher, store, events: list[dict]) -> list[dict]:
    """对 updated 事件逐条补转，结果写回事件、事件表和 netdisk_links。"""
    for ev in events:
        if ev.get("kind") != "updated":
            continue
        url = ev["url"]
        res = watcher.apply_update(ev)
        ok = bool(res.get("ok"))
        ev["applied"] = ok
        ev["apply_msg"] = res.get("msg") or ""
        if ok and res.get("share_url"):
            store.conn.execute(
                """UPDATE netdisk_links SET transfer_url=?, transfer_code=?,
                   updated_at=? WHERE url=?""",
                (res["share_url"], res.get("passcode") or "",
                 int(time.time()), url))
            store.conn.commit()
            ev["share_url"] = res["share_url"]
        detail = (res.get("msg") or "") + (
            f"；新分享 {res['share_url']}" if res.get("share_url") else "")
        store.add_share_event(url, ev.get("mid") or "",
                              "applied" if ok else "apply_failed", detail)
        if ok:
            log.info("已补转 %s：%s", url, res.get("msg"))
        else:
            log.warning("补转失败 %s：%s", url, res.get("msg"))
    return events


def make_watcher(cfg: dict, store, quark=None):
    """按配置选监听器：开了网盘管家桥接就用 PkWatcher（三盘），否则回落夸克 CLI。

    放在这里而不是各调用点自己判断：pipeline / run.py / 管理页三处都要用，
    各写一份迟早会出现「页面能扫、后台不扫」这种岔子。
    """
    pk = PkBridge(cfg)
    ok, _msg = pk.available()
    if ok:
        return PkWatcher(cfg, store, pk)
    from .sharewatch import ShareWatcher
    return ShareWatcher(cfg, store, quark)


def apply_events_any(watcher, store, events: list[dict]) -> list[dict]:
    """两种监听器的事件结构一致，分派到各自的回写逻辑。"""
    if isinstance(watcher, PkWatcher):
        return apply_events(watcher, store, events)
    from .sharewatch import apply_events as sw_apply
    return sw_apply(watcher, store, events)
