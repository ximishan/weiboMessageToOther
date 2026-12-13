# -*- coding: utf-8 -*-
"""源分享链接更新监听。

要解决的问题：博主把资源发出来之后，**同一个分享链接里还会继续加文件**
（补更、换版、追加合集）。我们只在抓到微博那一刻转存了一次，之后链接里
多出来的东西就漏了。这里负责发现「哪条链接变了、多了什么、要不要补转」。

两条检测通道，用途不同：

  1. share-detail 指纹 —— 通用，不要求转存过。
     递归列目录（默认根 + 一层子目录），把「路径 / 类型 / 大小 / 更新时间 / fid」
     连同 share_info 的 all_file_num、size、updated_at 一起做 sha1。
     指纹变了就是内容变了；code=41006 直接判 dead（博主删了分享）。

  2. get-share-update-files —— 只对**我们转存过**的链接有效（没转存过回 41043）。
     服务端直接给「相对上次转存新增了哪些文件」，比指纹更准，能拿到文件名。
     确认有新增后用 saveas-update 增量补进上次转存目录，不重复转已有的。

为什么不用 get-share-update-list 做主通道：它列的是「本账号转存过且有更新」的
全部链接，实测里面混着大量与微博无关的分享（游戏库等），拿它当主通道会
把无关链接也拉进来。这里只用它做「我方已转存链接」的旁证。

指纹深度默认 1（根目录 + 一层子目录）：博主常把新集塞进子目录，只看根目录
会漏；再深就成倍放大 CLI 调用次数（每层一次 node 进程），收益很低。
"""
from __future__ import annotations

import hashlib
import logging
import time
from dataclasses import dataclass, field

from .quark import Quark, QuarkError

log = logging.getLogger("sharewatch")

# 分享链接不可用的服务端码
DEAD_CODES = {
    41006: "分享链接不存在或已失效",
}
# get-share-update-files / saveas-update 的语义码
CODE_NOT_SAVED = 41043      # 这条链接我们没转存过，无法算增量
CODE_NO_UPDATE = 41040      # 分享没有更新


@dataclass
class Snapshot:
    url: str
    ok: bool = False
    status: str = "error"          # ok | dead | error
    msg: str = ""
    title: str = ""
    file_count: int = 0            # share_info.all_file_num
    total_size: int = 0            # share_info.size
    share_updated_at: int = 0      # 毫秒
    fingerprint: str = ""
    files: list[dict] = field(default_factory=list)      # 扁平清单（带 path）
    new_files: list[dict] = field(default_factory=list)  # 服务端增量（转存过才有）


class ShareWatcher:
    def __init__(self, cfg: dict, store, quark: Quark | None = None):
        self.cfg = cfg
        self.store = store
        sw = (cfg.get("share_watch") or {})
        self.quark = quark or Quark(cfg)
        self.depth = int(sw.get("depth", 1))
        self.max_items = int(sw.get("max_items", 300))
        self.page_size = int(sw.get("page_size", 50))
        self.throttle = float(sw.get("throttle", 1.0))

    # ---------------- 单条探测 ----------------
    def snapshot(self, url: str, passcode: str = "", depth: int | None = None) -> Snapshot:
        snap = Snapshot(url=url)
        try:
            r = self.quark.share_detail(url, passcode, pdir_fid="0",
                                        size=self.page_size)
        except QuarkError as e:
            snap.status, snap.msg = "error", str(e)
            return snap

        code = r.get("code")
        if code != 0:
            snap.status = "dead" if code in DEAD_CODES else "error"
            snap.msg = DEAD_CODES.get(code) or (r.get("msg") or f"code={code}")
            return snap

        d = r.get("data") or {}
        si = d.get("share_info") or {}
        snap.ok = True
        snap.status = "ok"
        snap.title = si.get("title") or ""
        snap.file_count = int(si.get("all_file_num") or 0)
        snap.total_size = int(si.get("size") or 0)
        snap.share_updated_at = int(si.get("updated_at") or 0)

        files: list[dict] = []
        budget = [self.max_items]
        self._walk(url, passcode, "0", "", depth if depth is not None else self.depth,
                   files, budget)
        snap.files = files
        snap.fingerprint = self._fingerprint(snap)
        return snap

    def _walk(self, url: str, passcode: str, pdir_fid: str, prefix: str,
              depth: int, out: list[dict], budget: list[int]) -> None:
        """列一层目录，目录项继续往下（受 depth 和条目预算限制）。"""
        page = 1
        while budget[0] > 0:
            try:
                r = self.quark.share_detail(url, passcode, pdir_fid=pdir_fid,
                                            page=page, size=self.page_size)
            except QuarkError as e:
                log.warning("列目录失败 %s pdir=%s: %s", url, pdir_fid, e)
                return
            if r.get("code") != 0:
                return
            d = r.get("data") or {}
            items = d.get("files") or []
            if not items:
                return
            for f in items:
                if budget[0] <= 0:
                    return
                budget[0] -= 1
                name = f.get("filename") or f.get("file_name") or ""
                is_dir = str(f.get("file_type")) == "0"
                path = f"{prefix}{name}"
                out.append({
                    "path": path,
                    "fid": f.get("fid") or "",
                    "dir": is_dir,
                    "size": int(f.get("size") or 0),
                    "updated_at": int(f.get("updated_at") or 0),
                })
                if is_dir and depth > 0 and f.get("fid"):
                    self._walk(url, passcode, f["fid"], path + "/",
                               depth - 1, out, budget)
                    if self.throttle:
                        time.sleep(self.throttle)
            # 翻页：服务端没给 has_next_page，就用「满页才继续』判断
            if len(items) < self.page_size:
                return
            page += 1

    @staticmethod
    def _fingerprint(snap: Snapshot) -> str:
        """内容指纹。share_info 的两个总量 + 扁平清单一起进 hash。

        只用总量会漏「同名文件被替换」（大小可能变但数量不变时还能靠 size 兜住，
        更新时间是最后一道保险）；只用清单会漏「分享整体被重写但条目看着一样」。

        share_info.updated_at **故意不进指纹**：实测它会随访问/转存自己往前跳
        （同一条链接两次探测相差 55 秒，文件一个没变），拿它当内容信号会天天误报。
        它只作为元数据存库，页面上能看到「分享最近活跃时间」。
        """
        parts = [f"n={snap.file_count}", f"sz={snap.total_size}"]
        for f in sorted(snap.files, key=lambda x: x["path"]):
            parts.append(f"{f['path']}|{int(f['dir'])}|{f['size']}|"
                         f"{f['updated_at']}|{f['fid']}")
        return hashlib.sha1("\n".join(parts).encode("utf-8")).hexdigest()[:32]

    # ---------------- 服务端增量（仅已转存链接） ----------------
    def update_files(self, url: str) -> dict:
        """相对上次转存新增的文件。返回 {ok, code, msg, files}。

        没转存过（41043）不算错误，只是这条通道不可用，调用方回落到指纹。
        """
        try:
            r = self.quark.share_update_files(url)
        except QuarkError as e:
            return {"ok": False, "code": None, "msg": str(e), "files": []}
        code = r.get("code")
        d = r.get("data") or {}
        files = [{
            "name": f.get("title") or f.get("filename") or f.get("file_name") or "",
            "fid": f.get("fid") or "",
            "size": int(f.get("size") or 0),
            "updated_at": int(f.get("updated_at") or 0),
        } for f in (d.get("files") or [])]
        if code == CODE_NOT_SAVED:
            return {"ok": False, "code": code, "msg": "未转存过，无增量通道",
                    "files": [], "not_saved": True}
        if code != 0:
            return {"ok": False, "code": code, "msg": r.get("msg") or f"code={code}",
                    "files": []}
        return {"ok": True, "code": 0, "msg": r.get("msg") or "", "files": files,
                "total": int(d.get("total") or len(files))}

    # ---------------- 扫描 ----------------
    def scan(self, limit: int = 20, urls: list[str] | None = None,
             throttle: float | None = None) -> list[dict]:
        """扫一遍源链接，返回本轮产生的事件列表。

        事件 kind：baseline（首次建档）/ updated / unchanged / dead / error
        """
        rows = self.store.quark_links(limit=limit, urls=urls)
        gap = self.throttle if throttle is None else throttle
        events: list[dict] = []
        for row in rows:
            url = row["url"]
            old = self.store.get_snapshot(url)
            snap = self.snapshot(url, row["passcode"] or "")

            if not snap.ok:
                self.store.upsert_snapshot(
                    url, mid=row["mid"], title=old["title"] if old else "",
                    fingerprint=old["fingerprint"] if old else "",
                    file_count=old["file_count"] if old else 0,
                    total_size=old["total_size"] if old else 0,
                    share_updated_at=old["share_updated_at"] if old else 0,
                    status=snap.status, msg=snap.msg)
                if not old or old["status"] != snap.status:
                    ev = {"url": url, "mid": row["mid"], "kind": snap.status,
                          "detail": snap.msg, "files": []}
                    self.store.add_share_event(url, row["mid"], snap.status, snap.msg)
                    events.append(ev)
                    log.warning("分享链接不可用：%s（%s）", url, snap.msg)
                else:
                    events.append({"url": url, "mid": row["mid"], "kind": "unchanged",
                                   "detail": snap.msg, "files": []})
                if gap:
                    time.sleep(gap)
                continue

            # 已转存过的链接再问一次服务端增量，能拿到具体新增文件名
            inc = None
            if row["status"] == "saved":
                inc = self.update_files(url)
                if inc.get("ok"):
                    snap.new_files = inc["files"]

            if not old:
                kind, detail, files = "baseline", f"首次建档：{snap.title}", []
            elif old["fingerprint"] != snap.fingerprint:
                kind = "updated"
                files = snap.new_files or self._diff_files(old, snap)
                detail = (f"{snap.title}：{len(files)} 项变化"
                          if files else f"{snap.title}：内容指纹变化")
            else:
                kind, detail, files = "unchanged", "", []

            self.store.upsert_snapshot(
                url, mid=row["mid"], title=snap.title, fingerprint=snap.fingerprint,
                file_count=snap.file_count, total_size=snap.total_size,
                share_updated_at=snap.share_updated_at, status="ok", msg="",
                files=snap.files)
            if kind in ("baseline", "updated"):
                self.store.add_share_event(url, row["mid"], kind, detail,
                                           files=files)
                if kind == "updated":
                    log.info("分享有更新：%s（%s）", url, detail)
                else:
                    log.info("分享建档：%s（%s）", url, snap.title)
            events.append({"url": url, "mid": row["mid"], "kind": kind,
                           "detail": detail, "files": files,
                           "title": snap.title,
                           "new_files": snap.new_files,
                           "transfer_url": row["transfer_url"] or ""})
            if gap:
                time.sleep(gap)
        return events

    @staticmethod
    def _diff_files(old_row, snap: Snapshot) -> list[dict]:
        """指纹变了但拿不到服务端增量时，用上次存的清单做差。

        上次清单存在 share_snapshots.files_json 里；没有就退化成「总量变化」描述。
        """
        import json as _json
        prev = []
        raw = old_row["files_json"] if "files_json" in old_row.keys() else ""
        if raw:
            try:
                prev = _json.loads(raw)
            except ValueError:
                prev = []
        if not prev:
            return [{"name": f"文件数 {old_row['file_count']} → {snap.file_count}",
                     "size": snap.total_size, "fid": "", "updated_at": 0}]
        prev_map = {p.get("path"): p for p in prev}
        now_map = {f["path"]: f for f in snap.files}
        out = []
        for path, f in now_map.items():
            p = prev_map.get(path)
            if p is None:
                out.append({"name": f"新增 {path}", "size": f["size"],
                            "fid": f["fid"], "updated_at": f["updated_at"]})
            elif (int(p.get("size") or 0) != f["size"]
                  or int(p.get("updated_at") or 0) != f["updated_at"]):
                out.append({"name": f"变更 {path}", "size": f["size"],
                            "fid": f["fid"], "updated_at": f["updated_at"]})
        for path in prev_map:
            if path not in now_map:
                out.append({"name": f"移除 {path}", "size": 0, "fid": "",
                            "updated_at": 0})
        if not out:
            # 列到的清单没变，但总量变了：变化发生在递归深度之外（或条目被整体替换）。
            # 这时给一条总量摘要，至少让人知道「确实变了、变在哪一层看不到」。
            out.append({
                "name": (f"总量变化：文件 {old_row['file_count']} → {snap.file_count}，"
                         f"大小 {old_row['total_size']} → {snap.total_size}"),
                "size": snap.total_size, "fid": "", "updated_at": 0})
        return out

    # ---------------- 增量补转 ----------------
    def apply_update(self, url: str, share: bool = True) -> dict:
        """把新增文件补进上次转存目录，必要时重发我方分享链接。

        只对转存过的链接有效；没转存过就回 not_saved，让调用方走整条转存。
        """
        inc = self.update_files(url)
        if not inc.get("ok"):
            return {"ok": False, "msg": inc.get("msg") or "无法查询增量",
                    "not_saved": bool(inc.get("not_saved")), "files": []}
        if not inc["files"]:
            return {"ok": False, "msg": "没有新增文件，不用补转", "files": [],
                    "no_update": True}

        try:
            r = self.quark.saveas_update(url)
        except QuarkError as e:
            return {"ok": False, "msg": str(e), "files": inc["files"]}
        if r.get("code") == CODE_NO_UPDATE:
            return {"ok": False, "msg": "服务端判定无更新", "files": inc["files"],
                    "no_update": True}
        if r.get("code") != 0:
            return {"ok": False, "msg": r.get("msg") or f"code={r.get('code')}",
                    "files": inc["files"]}

        data = r.get("data") or {}
        save_as = data.get("save_as") or {}
        pdir_fid = (save_as.get("to_pdir_fid") or "").strip()
        pdir_name = (save_as.get("to_pdir_name") or "").strip()

        out = {"ok": True, "files": inc["files"], "pdir_fid": pdir_fid,
               "pdir_name": pdir_name, "share_url": "", "passcode": "",
               "msg": r.get("msg") or "已补转"}
        if share and pdir_fid:
            try:
                sh = self.quark.share(pdir_fid, pdir_name or "资源更新")
                if sh.get("code") == 0:
                    sd = sh.get("data") or {}
                    out["share_url"] = sd.get("share_url", "")
                    out["passcode"] = sd.get("passcode", "")
                else:
                    out["msg"] += f"；重发分享失败：{sh.get('msg')}"
            except QuarkError as e:
                out["msg"] += f"；重发分享失败：{e}"
        return out


def apply_events(watcher: ShareWatcher, store, events: list[dict]) -> list[dict]:
    """对 updated 事件逐条补转，结果写回事件、事件表和 netdisk_links。

    抽成模块级函数是因为 CLI、管理页、watch 三处都要用同一套回写逻辑，
    各写一份迟早会漏掉「换分享链接」那一步。
    """
    for ev in events:
        if ev.get("kind") != "updated":
            continue
        url = ev["url"]
        res = watcher.apply_update(url)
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
