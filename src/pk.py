# -*- coding: utf-8 -*-
"""网盘管家桥接客户端（pipeline 侧，Python 3.13 可用）。

网盘管家的适配器是 3.12 字节码，本进程加载不了，所以这里只做一件事：
把请求丢给 tools/pk_bridge.py（3.12 常驻子进程），拿 JSON 回来。
子进程用完不关 —— 模块 import 200ms、每次还要重塞 cookie，
一轮十几条链接省下的时间很可观；真挂了会自动重拉。

config.netdisk.pk：
    {
      "enabled": true,
      "python": "C:/Users/Administrator/AppData/Local/Programs/Python/Python312/python.exe",
      "bridge": "tools/pk_bridge.py",
      "target_dir": "/微博资源",
      "acc_id": {"quark": "", "baidu": "", "xunlei": ""},
      "share_period": 0
    }

acc_id 留空就用网盘管家里那个盘的「当前账号」。
"""
from __future__ import annotations

import json
import logging
import os
import subprocess
import threading
import time
from pathlib import Path

log = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_PY = r"C:\Users\Administrator\AppData\Local\Programs\Python\Python312\python.exe"

# 3.12 解释器常见位置，找不到就报错让人配 netdisk.pk.python
PY_CANDIDATES = [
    DEFAULT_PY,
    r"C:\Python312\python.exe",
    r"C:\Program Files\Python312\python.exe",
]


class PkError(RuntimeError):
    pass


class PkBridge:
    """常驻桥接子进程。一行 JSON 进，一行 JSON 出。"""

    def __init__(self, cfg: dict):
        n = (cfg.get("netdisk") or {})
        pk = (n.get("pk") or {})
        self.enabled = bool(pk.get("enabled", False))
        self.python = (pk.get("python") or "").strip()
        self.bridge = Path(pk.get("bridge") or (ROOT / "tools" / "pk_bridge.py"))
        if not self.bridge.is_absolute():
            self.bridge = ROOT / self.bridge
        self.target_dir = (pk.get("target_dir") or "/").rstrip("/") or "/"
        self.acc_id = pk.get("acc_id") or {}
        self.period = int(pk.get("share_period") or 0)
        # 同名合并：目标目录已有同名目录时只补差异，不新建 (1)(2) 副本
        self.merge = bool(pk.get("merge_same_name", True))
        # 目录已经分享过就沿用原链接（内容更新，旧链接自动跟着更新）
        self.reuse_share = bool(pk.get("reuse_share", True))
        self.timeout = int(pk.get("timeout") or 900)
        self._proc: subprocess.Popen | None = None
        self._lock = threading.Lock()
        self._seq = 0

    # ---------------- 进程管理 ----------------
    def _find_python(self) -> str:
        if self.python and Path(self.python).exists():
            return self.python
        for c in PY_CANDIDATES:
            if Path(c).exists():
                return c
        raise PkError("找不到 Python 3.12（网盘管家的 .pyc 是 3.12 字节码），"
                      "在 config.netdisk.pk.python 里指定路径")

    def available(self) -> tuple[bool, str]:
        if not self.enabled:
            return False, "netdisk.pk.enabled 未开启"
        if not self.bridge.exists():
            return False, f"桥接脚本不存在: {self.bridge}"
        if not (ROOT / "vendor" / "pankeeper" / "pankeeper_tool.pyc").exists():
            return False, "没抽适配器模块，先跑 python tools/pk_extract.py"
        try:
            self._find_python()
        except PkError as e:
            return False, str(e)
        return True, "ok"

    def _spawn(self) -> subprocess.Popen:
        py = self._find_python()
        env = os.environ.copy()
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONUTF8"] = "1"
        kw = {}
        if os.name == "nt":
            # 不给这个标志，后台服务里每次调用都会闪一个黑框
            kw["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        p = subprocess.Popen(
            [py, str(self.bridge)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace",
            env=env, cwd=str(ROOT), **kw)
        return p

    def _ensure(self) -> subprocess.Popen:
        if self._proc is not None and self._proc.poll() is None:
            return self._proc
        self._proc = self._spawn()
        return self._proc

    def close(self) -> None:
        with self._lock:
            p, self._proc = self._proc, None
        if p is None:
            return
        try:
            if p.stdin:
                p.stdin.close()
        except Exception:
            pass
        try:
            p.wait(timeout=5)
        except Exception:
            try:
                p.kill()
            except Exception:
                pass

    # ---------------- 调用 ----------------
    def call(self, op: str, **kw) -> dict:
        ok, msg = self.available()
        if not ok:
            raise PkError(msg)
        with self._lock:
            self._seq += 1
            rid = self._seq
            last = None
            for attempt in (1, 2):
                p = self._ensure()
                try:
                    assert p.stdin and p.stdout
                    p.stdin.write(json.dumps({"id": rid, "op": op, **kw},
                                             ensure_ascii=False) + "\n")
                    p.stdin.flush()
                    line = p.stdout.readline()
                    if not line:
                        raise PkError("桥接进程没有响应（可能已退出）")
                    resp = json.loads(line)
                except (BrokenPipeError, OSError, ValueError) as e:
                    last = e
                    self._proc = None
                    try:
                        p.kill()
                    except Exception:
                        pass
                    if attempt == 1:
                        log.warning("桥接进程异常，重启后重试：%s", e)
                        continue
                    raise PkError(f"桥接调用失败：{e}") from e
                if resp.get("ok"):
                    return resp.get("data") or {}
                raise PkError(resp.get("msg") or f"{op} 失败")
            raise PkError(f"桥接调用失败：{last}")

    # ---------------- 业务封装 ----------------
    def accounts(self) -> dict:
        return self.call("accounts")

    def check(self, pan: str) -> dict:
        return self.call("check", pan=pan, acc_id=self.acc_id.get(pan, ""))

    def authed(self, pan: str) -> bool:
        try:
            return bool(self.check(pan).get("login"))
        except PkError:
            return False

    def list_files(self, pan: str, path: str = "/", limit: int = 200) -> list[dict]:
        return self.call("list", pan=pan, path=path, limit=limit,
                         acc_id=self.acc_id.get(pan, "")).get("files", [])

    def inspect(self, pan: str, url: str, pwd: str = "",
                top_only: bool = False) -> list[dict]:
        return self.call("inspect", pan=pan, url=url, pwd=pwd, top_only=top_only,
                         acc_id=self.acc_id.get(pan, "")).get("items", [])

    def transfer_share(self, pan: str, url: str, pwd: str = "",
                       title: str = "", target_dir: str = "") -> dict:
        """转存 + 分享。返回 {ok, share_url, passcode, save_path, name, msg}。"""
        try:
            d = self.call("transfer_share", pan=pan, url=url, pwd=pwd or "",
                          target_dir=target_dir or self.target_dir,
                          title=title or "", period=self.period,
                          merge=self.merge, reuse_share=self.reuse_share,
                          acc_id=self.acc_id.get(pan, ""))
        except PkError as e:
            return {"ok": False, "share_url": "", "passcode": "", "save_path": "",
                    "msg": str(e)}
        return {
            "ok": bool(d.get("share_url")),
            "share_url": d.get("share_url", ""),
            "passcode": d.get("passcode", ""),
            "save_path": d.get("save_path", ""),
            "name": d.get("name", ""),
            "msg": d.get("msg", ""),
            "account": d.get("account", ""),
            "merged": bool(d.get("merged")),
            "stat": d.get("stat") or {},
        }

    def transfer_items(self, pan: str, url: str, pwd: str, fids: list[str],
                       target_dir: str = "") -> dict:
        try:
            d = self.call("transfer_items", pan=pan, url=url, pwd=pwd or "",
                          fids=fids, target_dir=target_dir or self.target_dir,
                          acc_id=self.acc_id.get(pan, ""))
        except PkError as e:
            return {"ok": False, "msg": str(e), "name": ""}
        return {"ok": True, "name": d.get("name", ""), "msg": ""}

    def share_path(self, pan: str, path: str, title: str = "",
                   pwd: str = "") -> dict:
        try:
            d = self.call("share", pan=pan, path=path, title=title or "",
                          pwd=pwd or "", period=self.period,
                          acc_id=self.acc_id.get(pan, ""))
        except PkError as e:
            return {"ok": False, "msg": str(e), "share_url": "", "passcode": ""}
        rows = d.get("shares") or []
        r = rows[0] if rows else {}
        return {"ok": bool(r.get("share_url")),
                "share_url": r.get("share_url", ""),
                "passcode": r.get("passcode", ""),
                "msg": "" if r.get("share_url") else "没拿到分享链接"}

    # ---------------- 整理用 ----------------
    def mkdir(self, pan: str, path: str) -> dict:
        try:
            self.call("mkdir", pan=pan, path=path,
                      acc_id=self.acc_id.get(pan, ""))
        except PkError as e:
            return {"ok": False, "msg": str(e)}
        return {"ok": True, "msg": ""}

    def delete_path(self, pan: str, path: str) -> dict:
        try:
            self.call("delete", pan=pan, path=path,
                      acc_id=self.acc_id.get(pan, ""))
        except PkError as e:
            return {"ok": False, "msg": str(e)}
        return {"ok": True, "msg": ""}

    def share_list(self, pan: str) -> list[dict]:
        try:
            return self.call("share_list", pan=pan,
                             acc_id=self.acc_id.get(pan, "")).get("shares", [])
        except PkError as e:
            log.warning("拉分享列表失败：%s", e)
            return []

    def cancel_share(self, pan: str, share_ids: list[str]) -> dict:
        try:
            self.call("cancel_share", pan=pan, share_ids=share_ids,
                      acc_id=self.acc_id.get(pan, ""))
        except PkError as e:
            return {"ok": False, "msg": str(e)}
        return {"ok": True, "msg": ""}


# 网盘管家支持的盘 —— 决定 netdisk 走不走桥接
PK_PANS = ("quark", "baidu", "xunlei")


def ensure_extracted() -> tuple[bool, str]:
    """确保 vendor/pankeeper/pankeeper_tool.pyc 在，exe 升级后自动重抽。"""
    try:
        from tools.pk_extract import extract, find_exe
    except Exception as e:
        return False, f"导入抽取脚本失败：{e}"
    try:
        r = extract(find_exe())
        return True, "已缓存" if r.get("cached") else "已重新抽取"
    except SystemExit as e:
        return False, str(e)
    except Exception as e:
        return False, f"{type(e).__name__}: {e}"
