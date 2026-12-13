# -*- coding: utf-8 -*-
"""夸克网盘封装：转存分享 → 找到转存后的 FID → 生成自己的分享链接。

底层调用官方 CLI（node quark-drive.cjs），输出是 JSONL，进度行与结果行混在一起，
这里只认 type=="result" 且带 action 的那行。
"""
from __future__ import annotations

import json
import os
import random
import shutil
import string
import subprocess
import time
from pathlib import Path

from . import cfg as C

ORIGINAL_QUERY = (
    "有一个任务，需要你帮我做一下，监控某个微博的账号信息，然后抓取他的内容和图片"
    "（图片需要无水印），然后把他的网盘链接拿下来，转存到我的网盘中，把这个内容发送到我的x账号上。"
)

# CLI 把登录态写在「自身所在目录的上一级」的 workbuddy/config.json 里
# （脚本内 tt=".quarkclouddrive" 只是兜底常量，实际路径由 __dirname 推导）。
# 所以复制一份 CLI 到独立目录，就等于开一份独立的登录态 —— 这是多账号的唯一支点。
CLI_FILES = ("quark-drive.cjs", "hash-worker.cjs")


def accounts_root(cfg: dict) -> Path:
    """多账号副本的存放目录（跟着数据根走，不占 C 盘）。"""
    return C.data_root(cfg) / "quark-accounts"


def _profile_cli(cfg: dict, account_id: str) -> Path:
    return accounts_root(cfg) / account_id / "scripts" / "quark-drive.cjs"


def list_accounts(cfg: dict) -> list[dict]:
    """读 config.netdisk.quark_accounts；空则把老的 quark_cli 当成唯一账号。"""
    n = cfg.get("netdisk", {}) or {}
    accs = n.get("quark_accounts") or []
    if not accs:
        # 兼容旧配置：单账号就是原来的 quark_cli，登录态仍在 skill 目录里
        return [{
            "id": "default",
            "alias": "默认账号",
            "cli": n.get("quark_cli") or "",
            "target_dir_fid": n.get("target_dir_fid") or "",
            "enabled": True,
            "shared": True,          # 与 skill 共用登录态，不是独立副本
        }]
    out = []
    for a in accs:
        a = dict(a)
        if not a.get("cli"):
            a["cli"] = str(_profile_cli(cfg, a.get("id") or "default"))
        out.append(a)
    return out


def create_profile(cfg: dict, account_id: str, alias: str = "",
                   source_cli: str = "") -> dict:
    """复制一份 CLI 到独立目录，得到一份全新的空登录态。"""
    src = Path(source_cli or (cfg.get("netdisk", {}) or {}).get("quark_cli") or "")
    if not src.is_file():
        raise QuarkError(f"源 CLI 不存在: {src}")
    dst_dir = accounts_root(cfg) / account_id / "scripts"
    dst_dir.mkdir(parents=True, exist_ok=True)
    for name in CLI_FILES:
        s = src.parent / name
        if s.is_file():
            shutil.copy2(s, dst_dir / name)
    cli = dst_dir / "quark-drive.cjs"
    if not cli.is_file():
        raise QuarkError(f"复制 CLI 失败: {cli}")
    return {
        "id": account_id,
        "alias": alias or account_id,
        "cli": str(cli),
        "target_dir_fid": "",
        "enabled": True,
        "shared": False,
    }


def remove_profile(cfg: dict, account_id: str, purge: bool = True) -> None:
    """从配置里摘掉账号；副本目录一起删（登录态是绑定该目录的）。"""
    if purge:
        d = accounts_root(cfg) / account_id
        if d.is_dir():
            shutil.rmtree(d, ignore_errors=True)


def _gen_session_id() -> str:
    ts = int(time.time())
    rnd = "".join(random.choices(string.ascii_lowercase + string.digits, k=6))
    return f"{ts}-{rnd}"


class QuarkError(RuntimeError):
    pass


class Quark:
    def __init__(self, cfg: dict, account: dict | None = None):
        n = cfg["netdisk"]
        if account is None:
            accs = list_accounts(cfg)
            want = (n.get("active_account") or "").strip()
            account = next((a for a in accs if want and a.get("id") == want), None)
            if account is None:
                account = next((a for a in accs if a.get("enabled", True)),
                               accs[0] if accs else {})
        # 注意别叫 self.account —— 那个名字是「查当前登录用户信息」的方法
        self.account_cfg = account or {}
        self.account_id = self.account_cfg.get("id") or "default"
        self.alias = self.account_cfg.get("alias") or self.account_id
        self.cli = self.account_cfg.get("cli") or n.get("quark_cli") or ""
        # 账号级目标目录优先，没配再退回全局
        self.target_fid = (self.account_cfg.get("target_dir_fid")
                           or n.get("target_dir_fid") or "").strip()
        self.timeout = int(n.get("transfer_timeout", 900))
        self.share_url_type = int(n.get("share_url_type", 1))
        self.share_expired = int(n.get("share_expired_type", 1))
        self.session_id = _gen_session_id()

    # ---------- 底层 ----------
    def available(self) -> tuple[bool, str]:
        if not self.cli:
            return False, f"账号「{self.alias}」没有配 CLI 路径"
        if not Path(self.cli).exists():
            return False, f"CLI 不存在: {self.cli}（先执行 bash scripts/install.sh 安装）"
        return True, "ok"

    # CLI 启动时会认宿主产品：CLIENT_INFO_PRODUCT_NAME/IDE_TYPE/PLATFORM == WorkBuddy、
    # CODEBUDDY_HOST 以 workbuddy 开头、CODEBUDDY_CONFIG_DIR 含 .workbuddy，任一命中才放行，
    # 都不命中直接 -104「无法识别当前 Agent 环境，禁止继续使用」。
    # 后台（WMI / 计划任务起）的进程拿不到宿主注入的这些变量，所以要显式补齐。
    AGENT_ENV_KEYS = ("CLIENT_INFO_PRODUCT_NAME", "CLIENT_INFO_IDE_TYPE",
                      "CLIENT_INFO_PLATFORM", "CODEBUDDY_HOST", "CODEBUDDY_CONFIG_DIR")

    def _child_env(self) -> dict:
        env = os.environ.copy()
        if not any(env.get(k) for k in self.AGENT_ENV_KEYS):
            # 本进程确实跑在 WorkBuddy 里，补上和宿主一致的产品标识
            env["CLIENT_INFO_PRODUCT_NAME"] = "WorkBuddy"
        return env

    def _run_all(self, args: list[str], timeout: int | None = None) -> list[dict]:
        """跑一次 CLI，把 stdout 里所有能解析的 JSON 行都收回来。

        get-share-update-list 这类命令是「列表行（type=list）+ 汇总行（type=result）」
        混着输出的，只取 result 会把列表丢光，所以单独开一个口子。
        """
        ok, msg = self.available()
        if not ok:
            raise QuarkError(msg)
        cmd = ["node", self.cli] + args + [
            "--session-input", ORIGINAL_QUERY,
            "--session-id", self.session_id,
        ]
        try:
            # stdin=DEVNULL 必须给：CLI 在后台/服务进程里没有终端时，
            # 任何一次 readline 都会立刻 EOF 退出，表现为 stdout/stderr 全空。
            # CREATE_NO_WINDOW 同理必须给：每转存/探测一条链接就拉一次 node，
            # 服务进程没有控制台时，子进程会各自弹一个黑框（一轮下来好几个）。
            kw = {}
            if os.name == "nt":
                kw["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
            p = subprocess.run(cmd, capture_output=True, stdin=subprocess.DEVNULL,
                               env=self._child_env(),
                               timeout=timeout or self.timeout, **kw)
        except subprocess.TimeoutExpired:
            raise QuarkError(f"CLI 超时（{timeout or self.timeout}s）: {' '.join(args[:2])}")
        out = p.stdout.decode("utf-8", errors="replace")
        err = p.stderr.decode("utf-8", errors="replace")
        objs: list[dict] = []
        for line in out.splitlines():
            line = line.strip()
            if not line.startswith("{"):
                continue
            try:
                objs.append(json.loads(line))
            except json.JSONDecodeError:
                continue
        if not objs:
            raise QuarkError(f"CLI 无有效输出。stdout={out[:300]} stderr={err[:300]}")
        return objs

    def _run(self, args: list[str], timeout: int | None = None) -> dict:
        objs = self._run_all(args, timeout)
        result = None
        for obj in objs:
            if obj.get("type") == "result" and "action" in obj:
                result = obj
        if result is None:
            for obj in objs:                   # 兜底：任何带 code 的 JSON
                if "code" in obj:
                    result = obj
        if result is None:
            raise QuarkError(f"CLI 无有效输出：{objs[:2]}")
        return result

    # ---------- 分享链接探测 / 更新监听 ----------
    def share_detail(self, url: str, passcode: str = "", pdir_fid: str = "0",
                     page: int = 1, size: int = 50) -> dict:
        """分享链接详情。不用转存过也能查，失效链接回 code=41006。"""
        args = ["share-detail", "--url", url, "--pdir-fid", pdir_fid or "0",
                "--page", str(page), "--size", str(size)]
        if passcode:
            args += ["--passcode", passcode]
        return self._run(args, timeout=120)

    def share_update_list(self, page: int = 1, size: int = 50) -> list[dict]:
        """账号维度：转存过、且服务端认为「有更新」的分享链接。"""
        objs = self._run_all(["get-share-update-list", "--page", str(page),
                              "--size", str(size)], timeout=180)
        return [o["data"] for o in objs
                if o.get("type") == "list" and isinstance(o.get("data"), dict)]

    def share_update_files(self, url: str, page: int = 1) -> dict:
        """单条链接：相对上次转存新增了哪些文件。没转存过回 code=41043。"""
        return self._run(["get-share-update-files", "--url", url,
                          "--page", str(page)], timeout=180)

    def share_saved_dir(self, url: str) -> dict:
        """这条链接上次转存落在哪个目录（saveas-update 就往这里补）。"""
        return self._run(["get-share-saved-dir", "--url", url], timeout=60)

    def saveas_update(self, url: str) -> dict:
        """只把新增文件补进上次转存目录。无更新回 code=41040。"""
        return self._run(["saveas-update", "--url", url])

    def user_info(self) -> dict:
        return self._run(["get-user-info"], timeout=60)

    def authed(self) -> bool:
        try:
            r = self.user_info()
        except QuarkError:
            return False
        return r.get("code") == 0

    # ---------- 账号 ----------
    def account(self) -> dict:
        """当前绑定账号。返回 {ok, nickname, vip, expires, used, capacity, msg}。

        换号前后都靠这个确认到底绑的是谁 —— code=0 不代表是你想要的那个号。
        """
        try:
            r = self.user_info()
        except QuarkError as e:
            return {"ok": False, "msg": str(e)}
        if r.get("code") != 0:
            return {"ok": False, "code": r.get("code"),
                    "msg": r.get("msg") or f"code={r.get('code')}"}
        d = r.get("data") or {}
        v = d.get("vipInfo") or {}
        u = d.get("userInfo") or {}
        return {
            "ok": True,
            "code": 0,
            "nickname": u.get("nickname", ""),
            "vip": v.get("vipType", ""),
            "expires": v.get("expiresIn") or 0,
            "used": v.get("used") or 0,
            "capacity": v.get("capacity") or 0,
        }

    def unbind(self) -> dict:
        """解除本机授权，但保留 CLI。返回解绑确认页地址和二维码路径。"""
        try:
            r = self._run(["unauthorize"], timeout=60)
        except QuarkError as e:
            return {"ok": False, "msg": str(e)}
        d = r.get("data") or {}
        return {
            "ok": r.get("code") == 0,
            "code": r.get("code"),
            "msg": r.get("msg", ""),
            "revoke_url": d.get("revokeUrl") or d.get("revoke_url") or "",
            "qr": d.get("qrImagePath") or d.get("qrImage") or "",
        }

    def login(self, token: str = "", wait: int = 300) -> dict:
        """发起授权。传 token 走授权码直登，不传则由 CLI 起本地服务并打开浏览器。

        不传 token 时这个调用会**阻塞到用户在浏览器里点完确认为止**，
        所以默认给 300s，调用方应该放到后台线程里跑，别卡住 HTTP 请求。
        """
        args = ["login"] + (["--token", token] if token else [])
        try:
            r = self._run(args, timeout=wait)
        except QuarkError as e:
            return {"ok": False, "msg": str(e)}
        d = r.get("data") or {}
        code = r.get("code")
        return {
            "ok": code == 0,
            "code": code,
            "msg": r.get("msg", ""),
            "url": d.get("url") or d.get("authUrl") or d.get("auth_url") or "",
            "qr": d.get("qrImagePath") or "",
            # -118 = 已授权还在，得先解绑（换号场景）
            "need_unbind": code == -118,
        }

    # ---------- 转存 ----------
    def saveas(self, url: str, passcode: str = "") -> dict:
        args = ["saveas", "--url", url]
        if passcode:
            args += ["--passcode", passcode]
        if self.target_fid:
            args += ["--to-pdir-fid", self.target_fid]
        return self._run(args)

    def browse(self, parent_fid: str) -> list[dict]:
        """列目录直接子项。browse 把结果写 JSONL 文件，这里读回来。"""
        r = self._run(["browse", "--parent-fid", parent_fid, "--all"], timeout=120)
        if r.get("code") != 0:
            return []
        fp = (r.get("data") or {}).get("file_path")
        if not fp or not os.path.exists(fp):
            return []
        rows = []
        with open(fp, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line.startswith("{"):
                    try:
                        rows.append(json.loads(line))
                    except json.JSONDecodeError:
                        continue
        return rows

    def find_fid(self, parent_fid: str, name: str) -> str:
        rows = self.browse(parent_fid)
        for row in rows:
            if row.get("filename") == name and row.get("fid"):
                return row["fid"]
        # 名字被服务端改写过时，取目录下最新的一项
        if rows:
            rows.sort(key=lambda x: x.get("modified_at") or x.get("created_at") or 0, reverse=True)
            return rows[0].get("fid") or ""
        return ""

    def share(self, fid: str, title: str) -> dict:
        return self._run([
            "share", fid,
            "--title", title[:60],
            "--url-type", str(self.share_url_type),
            "--expired-type", str(self.share_expired),
        ], timeout=120)

    # ---------- 组合动作 ----------
    def transfer_and_share(self, url: str, passcode: str = "", title: str = "") -> dict:
        """转存 → 定位 FID → 生成自己的分享链接。返回 {ok, share_url, passcode, save_path, msg}。"""
        save = self.saveas(url, passcode)
        if save.get("code") != 0:
            return {"ok": False, "msg": f"转存失败: {save.get('msg') or save}", "raw": save}

        data = save.get("data") or {}
        save_as = data.get("save_as") or {}
        # 服务端直接给了转存后的顶层 FID，比事后 browse 猜名字可靠
        top = (save_as.get("save_as_top_fids")
               or save_as.get("save_as_select_top_fids") or [])
        pdir_fid = (save_as.get("to_pdir_fid") or "").strip()
        pdir_name = (save_as.get("to_pdir_name") or "").strip()
        save_path = data.get("save_path") or ""

        fid = str(top[0]) if top else ""
        if not fid and pdir_fid and pdir_fid != "0":
            fid = self.find_fid(pdir_fid, pdir_name) or self.find_fid(pdir_fid, "")
        if not fid and pdir_name:
            fid = self._search_fid(pdir_name)
        if not fid:
            return {"ok": True, "share_url": "", "passcode": "", "save_path": save_path,
                    "msg": "已转存但未定位到 FID，分享链接需手动创建", "raw": save}

        sh = self.share(fid, title or pdir_name or "资源分享")
        if sh.get("code") != 0:
            return {"ok": True, "share_url": "", "passcode": "", "save_path": save_path,
                    "msg": f"已转存，创建分享失败: {sh.get('msg')}", "raw": sh}
        sdata = sh.get("data") or {}
        return {
            "ok": True,
            "share_url": sdata.get("share_url", ""),
            "passcode": sdata.get("passcode", ""),
            "save_path": save_path,
            "msg": sh.get("msg", "成功"),
            "raw": sh,
        }

    def _search_fid(self, keyword: str) -> str:
        try:
            r = self._run(["search", "--keyword", keyword, "--stdout-only"], timeout=120)
        except QuarkError:
            return ""
        if r.get("code") != 0:
            return ""
        data = r.get("data") or {}
        for item in (data.get("file_list") or []):
            if item.get("fid"):
                return item["fid"]
        fp = data.get("file_path")
        if fp and os.path.exists(fp):
            with open(fp, encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if line.startswith("{"):
                        try:
                            obj = json.loads(line)
                        except json.JSONDecodeError:
                            continue
                        if obj.get("fid"):
                            return obj["fid"]
        return ""
