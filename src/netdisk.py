# -*- coding: utf-8 -*-
"""网盘转存统一入口：现在只接夸克，对外仍暴露一个 transfer()。

留这一层的原因：
  - 上游（pipeline、页面、命令行）不该关心底层是本机 CLI 还是别的通道
  - 换 provider 时只动这里，pipeline 不用改
  - 不支持的网盘要能降级成"记录下来、标 unsupported"，不阻塞发帖

config.netdisk：
    {
      "auto_transfer": true,
      "enabled": ["quark"],
      "quark_cli": ".../quark-drive.cjs",
      "target_dir_fid": ""
    }

linkx 仍然认百度/阿里/115 等链接，但转存只做夸克 —— 其他平台在库里
记成 unsupported，页面上能看到原始链接，动手存一次即可。
"""
from __future__ import annotations

import logging

from .quark import Quark, QuarkError, list_accounts

log = logging.getLogger(__name__)

# 域名 → provider。子域都算，避免 pan.quark.cn / drive.uc.cn 这种漏判
HOSTMAP = {
    "pan.quark.cn": "quark",
    "drive.uc.cn": "quark",
    "pan.baidu.com": "baidu",
    "yun.baidu.com": "baidu",
    "aliyundrive.com": "aliyun",
    "alipan.com": "aliyun",
    "cloud.189.cn": "189",
    "caiyun.139.com": "caiyun",
    "share.weiyun.com": "weiyun",
    "123pan.com": "123pan",
    "pan.xunlei.com": "xunlei",
}

# 这些平台认得出来但不会去转存，库里记 unsupported
SUPPORTED = ("quark",)

# 网盘管家桥接能覆盖的盘。开了 netdisk.pk.enabled 之后这三个都能自动转存。
PK_PANS = ("quark", "baidu", "xunlei")


def provider_of(url: str) -> str:
    u = (url or "").lower()
    for host, name in HOSTMAP.items():
        if host in u:
            return name
    return ""


class Netdisk:
    def __init__(self, cfg: dict):
        self.cfg = cfg
        n = cfg.get("netdisk", {}) or {}
        self.auto = bool(n.get("auto_transfer", True))
        self.enabled = [p for p in (n.get("enabled") or ["quark"]) if p]
        self.accounts = list_accounts(cfg)
        self.quark = self.quark_for()          # 默认账号（active_account 或第一个启用的）
        # 网盘管家桥接：能拿到夸克/百度/迅雷三盘，账号直接复用网盘管家已登录的
        from .pk import PkBridge
        self.pk = PkBridge(cfg)
        self.pk_ok, self.pk_msg = self.pk.available()

    # ---------- 账号 ----------
    def quark_for(self, account_id: str | None = None) -> Quark:
        """取某个账号的客户端；不传则用 active_account。"""
        if account_id:
            acc = next((a for a in self.accounts if a.get("id") == account_id), None)
            if acc is None:
                raise QuarkError(f"没有这个夸克账号: {account_id}")
            return Quark(self.cfg, acc)
        return Quark(self.cfg)

    def accounts_status(self, probe: bool = True) -> list[dict]:
        """每个账号一条状态。probe=False 只报配置，不打接口（页面首屏更快）。"""
        out = []
        active = (self.cfg.get("netdisk", {}) or {}).get("active_account") or ""
        for a in self.accounts:
            q = Quark(self.cfg, a)
            item = {
                "id": q.account_id,
                "alias": q.alias,
                "cli": q.cli,
                "enabled": bool(a.get("enabled", True)),
                "shared": bool(a.get("shared")),
                "is_active": (q.account_id == active) or (not active and a is self.accounts[0]),
                "target_dir_fid": q.target_fid,
                "configured": False,
                "authed": False,
                "msg": "",
            }
            ok, msg = q.available()
            item["configured"] = ok
            if ok and probe:
                acc = q.account()
                item["authed"] = bool(acc.get("ok"))
                item["nickname"] = acc.get("nickname", "")
                item["vip"] = acc.get("vip", "")
                item["expires"] = acc.get("expires")
                item["used"] = acc.get("used")
                item["capacity"] = acc.get("capacity")
                item["msg"] = "已授权" if acc.get("ok") else (acc.get("msg") or "未登录")
            elif not ok:
                item["msg"] = msg
            else:
                item["msg"] = "未检测"
            out.append(item)
        return out

    # ---------- 状态 ----------
    def status(self) -> dict:
        """给页面和命令行体检用。当前账号一项 + 全量账号列表。"""
        out: dict = {}
        if "quark" in self.enabled:
            ok, msg = self.quark.available()
            if not ok:
                out["quark"] = {"configured": False, "authed": False, "msg": msg,
                                "account_id": self.quark.account_id,
                                "alias": self.quark.alias}
            else:
                acc = self.quark.account()
                out["quark"] = {
                    "configured": True,
                    "authed": acc.get("ok", False),
                    "msg": "已授权" if acc.get("ok") else (
                        acc.get("msg") or "未授权"),
                    "nickname": acc.get("nickname", ""),
                    "vip": acc.get("vip", ""),
                    "expires": acc.get("expires"),
                    "used": acc.get("used"),
                    "capacity": acc.get("capacity"),
                    "code": acc.get("code"),
                    "account_id": self.quark.account_id,
                    "alias": self.quark.alias,
                }
        out["enabled"] = self.enabled
        out["supported"] = list(SUPPORTED)
        out["account_count"] = len([a for a in self.accounts if a.get("enabled", True)])
        return out

    def supports(self, provider: str) -> bool:
        if self.pk_ok and provider in PK_PANS:
            return True
        return provider in self.enabled and provider in SUPPORTED

    def _pk_transfer(self, provider: str, url: str, passcode: str,
                     title: str) -> dict:
        """走网盘管家桥接转存 + 分享。"""
        r = self.pk.transfer_share(provider, url, passcode, title=title)
        return {
            "ok": bool(r.get("ok")),
            "provider": provider,
            "share_url": r.get("share_url", ""),
            "passcode": r.get("passcode", ""),
            "save_path": r.get("save_path", ""),
            "msg": r.get("msg", ""),
            "errno": None,
            "account": r.get("account", ""),
            "account_id": self.pk.acc_id.get(provider, ""),
            "via": "pankeeper",
        }

    # ---------- 转存 ----------
    def pick(self) -> Quark:
        """按顺序挑一个真的能用的账号：active 优先，未授权就顺延到下一个。

        每个候选探一次 get-user-info（通常 <1s），比拿主号失败再回滚便宜。
        全都不行时返回 active，让调用方拿到真实的报错。
        """
        cands = [self.quark]
        for a in self.accounts:
            if a.get("id") != self.quark.account_id and a.get("enabled", True):
                cands.append(Quark(self.cfg, a))
        for q in cands:
            ok, _ = q.available()
            if ok and q.authed():
                return q
        return self.quark

    def transfer(self, url: str, passcode: str = "", title: str = "",
                 account_id: str | None = None) -> dict:
        """统一返回 {ok, provider, share_url, passcode, save_path, msg, errno, account}。"""
        provider = provider_of(url)
        if not provider:
            return {"ok": False, "provider": "", "msg": f"不认识这个网盘: {url}",
                    "share_url": "", "passcode": "", "save_path": ""}
        # 桥接优先：百度/迅雷只有这一条路，夸克走它也能少起一个 node 进程
        if self.pk_ok and provider in PK_PANS:
            return self._pk_transfer(provider, url, passcode, title)
        if provider not in SUPPORTED:
            return {"ok": False, "provider": provider,
                    "msg": f"{provider} 不自动转存，需手动保存（原始链接已记录）",
                    "share_url": "", "passcode": "", "save_path": ""}
        if provider not in self.enabled:
            return {"ok": False, "provider": provider,
                    "msg": f"{provider} 未在 netdisk.enabled 里启用",
                    "share_url": "", "passcode": "", "save_path": ""}

        try:
            q = self.quark_for(account_id) if account_id else self.pick()
        except QuarkError as e:
            return {"ok": False, "provider": provider, "msg": str(e),
                    "share_url": "", "passcode": "", "save_path": ""}

        try:
            r = q.transfer_and_share(url, passcode, title=title)
        except QuarkError as e:
            log.warning("%s 转存失败（%s）%s: %s", provider, q.alias, url, e)
            return {"ok": False, "provider": provider, "msg": str(e),
                    "errno": getattr(e, "errno", None), "account": q.alias,
                    "account_id": q.account_id,
                    "share_url": "", "passcode": "", "save_path": ""}
        except Exception as e:                       # CLI 崩了之类，别让整轮停
            log.exception("%s 转存异常（%s）", provider, q.alias)
            return {"ok": False, "provider": provider, "msg": f"{type(e).__name__}: {e}",
                    "account": q.alias, "account_id": q.account_id,
                    "share_url": "", "passcode": "", "save_path": ""}

        return {
            "ok": bool(r.get("ok")),
            "provider": provider,
            "share_url": r.get("share_url", ""),
            "passcode": r.get("passcode", ""),
            "save_path": r.get("save_path", ""),
            "msg": r.get("msg", ""),
            "errno": r.get("errno"),
            "account": q.alias,
            "account_id": q.account_id,
            "raw": r,
        }
