# -*- coding: utf-8 -*-
"""配置加载：config.json + 环境变量覆盖。"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
CONFIG_PATH = ROOT / "config.json"

# 环境变量 -> 配置路径，用于 CI / 定时任务里不落盘敏感值
ENV_MAP = {
    "WEIBO_UID": ("weibo", "uid"),
    "WEIBO_UIDS": ("weibo", "uids"),
    "WEIBO_COOKIE": ("weibo", "cookie"),
    "X_AUTH_TOKEN": ("x", "cookie_mode", "auth_token"),
    "X_CT0": ("x", "cookie_mode", "ct0"),
    "X_CONSUMER_KEY": ("x", "oauth1_mode", "consumer_key"),
    "X_CONSUMER_SECRET": ("x", "oauth1_mode", "consumer_secret"),
    "X_ACCESS_TOKEN": ("x", "oauth1_mode", "access_token"),
    "X_ACCESS_SECRET": ("x", "oauth1_mode", "access_token_secret"),
    "QUARK_CLI": ("netdisk", "quark_cli"),
    "PIPELINE_DRY_RUN": ("runtime", "dry_run"),
}

_bool_env = {"PIPELINE_DRY_RUN"}
_list_env = {"WEIBO_UIDS"}

# 微博 UID 就是纯数字；主页链接 / uid:xxx / ?uid=xxx 都抽这一串
UID_RE = re.compile(r"(\d{5,})")


def norm_uid(raw: Any) -> str:
    """把用户可能粘进来的各种写法归一成数字 UID。

    认这些：7982893314 / uid:7982893314 / https://weibo.com/u/7982893314
           / https://weibo.com/7982893314?is_all=1 / m.weibo.cn/u/7982893314
    认不出的返回空串，由调用方决定是跳过还是报错。
    """
    s = str(raw or "").strip()
    if not s:
        return ""
    if s.isdigit():
        return s
    m = UID_RE.search(s)
    return m.group(1) if m else ""


def weibo_uids(cfg: dict) -> list[str]:
    """取全部待监控账号：weibo.uids 为主，weibo.uid 兼容老配置，去重保序。"""
    w = cfg.get("weibo") or {}
    raw: list[Any] = []
    raw.extend(w.get("uids") or [])
    raw.append(w.get("uid"))
    out: list[str] = []
    for item in raw:
        u = norm_uid(item)
        if u and u not in out:
            out.append(u)
    return out


def _deep_get(d: dict, path: tuple[str, ...]) -> Any:
    cur: Any = d
    for key in path:
        if not isinstance(cur, dict) or key not in cur:
            return None
        cur = cur[key]
    return cur


def _deep_set(d: dict, path: tuple[str, ...], value: Any) -> None:
    cur = d
    for key in path[:-1]:
        cur = cur.setdefault(key, {})
    cur[path[-1]] = value


def load(path: Path | str | None = None) -> dict:
    """读配置并应用环境变量覆盖。缺省值补齐，保证下游不用做 hasattr 判断。"""
    p = Path(path) if path else CONFIG_PATH
    with open(p, encoding="utf-8") as f:
        cfg = json.load(f)

    for env, cfg_path in ENV_MAP.items():
        if env not in os.environ:
            continue
        raw = os.environ[env]
        if env in _bool_env:
            _deep_set(cfg, cfg_path, raw.strip().lower() in ("1", "true", "yes", "on"))
        elif env in _list_env:
            parts = [x for x in re.split(r"[,;\s]+", raw) if x]
            _deep_set(cfg, cfg_path, parts)
        else:
            _deep_set(cfg, cfg_path, raw)

    # 多账号归一：uids 是唯一真源，uid 保留兼容（取第一个）
    uids = weibo_uids(cfg)
    w = cfg.setdefault("weibo", {})
    w["uids"] = uids
    if uids:
        w["uid"] = uids[0]

    # 相对路径一律锚到「数据根」，避免从别的 cwd 启动时写错位置。
    # data_root 把库、日志、媒体、cookies.txt 全挪出项目盘（默认 D 盘），
    # 项目目录只留代码和配置；留空则退回项目根（老行为）。
    root = Path(cfg.get("runtime", {}).get("data_root") or ROOT)
    if not root.is_absolute():
        root = ROOT / root
    root.mkdir(parents=True, exist_ok=True)

    for section, key in (("media", "dir"), ("runtime", "db"), ("runtime", "log")):
        val = cfg.get(section, {}).get(key)
        if val and not os.path.isabs(val):
            cfg[section][key] = str(root / val)

    for section in ("media", "runtime"):
        d = cfg.get(section, {}).get("dir") or cfg.get(section, {}).get("log")
        target = d or cfg.get(section, {}).get("db")
        if target:
            Path(target).parent.mkdir(parents=True, exist_ok=True)

    return cfg


def data_root(cfg: dict | None = None) -> Path:
    """数据根目录（库 / 日志 / 媒体 / cookies.txt 的落点）。"""
    cfg = cfg if cfg is not None else load()
    p = Path(cfg.get("runtime", {}).get("data_root") or ROOT)
    return p if p.is_absolute() else (ROOT / p)


def require(cfg: dict, checks: list[tuple[str, tuple[str, ...]]]) -> list[str]:
    """返回缺失项的人话列表，由调用方决定抛错还是降级。"""
    missing = []
    for label, path in checks:
        val = _deep_get(cfg, path)
        if val is None or (isinstance(val, str) and not val.strip()):
            missing.append(f"{label} (config: {'.'.join(path)})")
    return missing
