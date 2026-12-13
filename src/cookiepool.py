# -*- coding: utf-8 -*-
"""微博 Cookie 池：多账号轮换，单号被风控立刻换下一个。

存在的理由很直接：微博对同一 SUB 的请求频率敏感，一个号连抓几十条就开始返回
432 / ok:-100 / HTML 登录页。带一个池子，被限的号自动冷却，其余号接着干。

状态机：
    active    可调度
    cooldown  刚失败，冷却中（cooldown_until 到点自动回到 active）
    invalid   连续失效 3 次，需人工换 Cookie（页面上可一键复活）

轮换策略：在 active 且未冷却的号里，取 last_used 最小（最久没用）的那个 —— 天然均摊，
不需要额外计数。每用一次刷新 last_used。
"""
from __future__ import annotations

import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS weibo_cookies (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    label          TEXT,                     -- 备注：哪个号（页面上显示）
    cookie         TEXT NOT NULL UNIQUE,
    account_name   TEXT DEFAULT '',           -- 这条 Cookie 实际登录的微博昵称
    account_uid    TEXT DEFAULT '',           -- 对应 UID，用来对账是不是自己那个号
    status         TEXT DEFAULT 'active',     -- active|cooldown|invalid
    ok_count       INTEGER DEFAULT 0,
    fail_count     INTEGER DEFAULT 0,
    last_used      INTEGER DEFAULT 0,
    cooldown_until INTEGER DEFAULT 0,
    last_error     TEXT,
    checked_at     INTEGER DEFAULT 0,
    created_at     INTEGER
);
CREATE INDEX IF NOT EXISTS idx_cookie_status ON weibo_cookies(status);
"""

# 老库补列：SQLite 没有 IF NOT EXISTS 的 ADD COLUMN，启动时比对表结构
MIGRATIONS = (
    ("account_name", "ALTER TABLE weibo_cookies ADD COLUMN account_name TEXT DEFAULT ''"),
    ("account_uid", "ALTER TABLE weibo_cookies ADD COLUMN account_uid TEXT DEFAULT ''"),
)

# 失败退避：60s、5min、30min。连错 3 次标 invalid
BACKOFF = (60, 300, 1800)
MAX_FAILS = 3

# 判定为"这个号废了"的响应特征
AUTH_HINTS = ("-100", "432", "418", "403", "登录", "login", "失效", "风控")


@dataclass
class CookieStat:
    id: int
    label: str
    status: str
    ok_count: int
    fail_count: int
    last_used: int
    cooldown_until: int
    last_error: str
    checked_at: int
    # 只回显尾部 12 位，完整串不出服务端
    preview: str
    account_name: str = ""
    account_uid: str = ""


class CookiePoolError(RuntimeError):
    pass


class CookiePool:
    def __init__(self, db_path: str):
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(db_path, timeout=30)
        self.conn.row_factory = sqlite3.Row
        # 与 Store 共用同一个库，watch 常驻时两边同时写
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA busy_timeout=30000")
        self.conn.executescript(SCHEMA)
        self._migrate()
        self.conn.commit()

    def _migrate(self) -> None:
        """老库少了 account_* 两列时补上，不然 SELECT * 之后取值会 KeyError。"""
        cols = {r["name"] for r in self.conn.execute("PRAGMA table_info(weibo_cookies)")}
        for col, sql in MIGRATIONS:
            if col not in cols:
                self.conn.execute(sql)

    # ---------- 增删查 ----------
    def add(self, cookie: str, label: str = "") -> tuple[bool, str]:
        c = (cookie or "").strip()
        if not c:
            return False, "空 Cookie"
        if "SUB=" not in c:
            return False, "缺少 SUB 字段 —— 没登录态，抓不到内容"
        try:
            self.conn.execute(
                "INSERT INTO weibo_cookies(cookie,label,created_at) VALUES(?,?,?)",
                (c, label.strip()[:40], int(time.time())),
            )
            self.conn.commit()
            return True, "已添加"
        except sqlite3.IntegrityError:
            return False, "这条 Cookie 已经在池子里"

    def add_many(self, text: str, label_prefix: str = "") -> tuple[int, list[str]]:
        """批量粘贴：一行一条，可带备注。

        行的形态：
            SUB=_2A25...; SCF=...                 纯 Cookie
            号A<TAB>SUB=_2A25...; SCF=...         备注 + TAB + Cookie
            号A SUB=_2A25...; SCF=...             备注 + 空格 + Cookie

        注意 Cookie 本身也含空格（`SUB=xxx; SCF=yyy`），所以判断备注时要求
        第一个 token 里没有 `=`，否则 "SUB=_2A25; SCF=ccc" 会被误拆成备注。
        """
        ok, msgs = 0, []
        for i, line in enumerate(text.splitlines(), 1):
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            label, cookie = "", line
            if "\t" in line:
                label, cookie = line.split("\t", 1)
            else:
                first, _, rest = line.partition(" ")
                if rest and "=" not in first and "SUB=" in rest:
                    label, cookie = first, rest
            if not label:
                label = f"{label_prefix}{i}" if label_prefix else f"号{i}"
            good, msg = self.add(cookie, label)
            if good:
                ok += 1
            else:
                msgs.append(f"第 {i} 行：{msg}")
        return ok, msgs

    def remove(self, cid: int) -> None:
        self.conn.execute("DELETE FROM weibo_cookies WHERE id=?", (cid,))
        self.conn.commit()

    def revive(self, cid: int) -> None:
        """人工确认已换新 Cookie 后，把号从 invalid 拉回 active。"""
        self.conn.execute(
            "UPDATE weibo_cookies SET status='active',fail_count=0,cooldown_until=0,"
            "last_error='' WHERE id=?", (cid,))
        self.conn.commit()

    def disable(self, cid: int) -> None:
        self.conn.execute("UPDATE weibo_cookies SET status='invalid',"
                          "last_error='手动停用' WHERE id=?", (cid,))
        self.conn.commit()

    def update_cookie(self, cid: int, cookie: str = "", label: str = "") -> None:
        if cookie.strip():
            self.conn.execute(
                "UPDATE weibo_cookies SET cookie=?,status='active',fail_count=0,"
                "cooldown_until=0,last_error='' WHERE id=?",
                (cookie.strip(), cid))
        if label.strip():
            self.conn.execute("UPDATE weibo_cookies SET label=? WHERE id=?",
                              (label.strip()[:40], cid))
        self.conn.commit()

    def stats(self) -> list[CookieStat]:
        rows = self.conn.execute(
            "SELECT * FROM weibo_cookies ORDER BY status='active' DESC, last_used DESC"
        ).fetchall()
        out = []
        for r in rows:
            ck = r["cookie"] or ""
            tail = ck[-12:] if len(ck) > 12 else ck
            out.append(CookieStat(
                id=r["id"], label=r["label"] or f"#{r['id']}", status=r["status"],
                ok_count=r["ok_count"] or 0, fail_count=r["fail_count"] or 0,
                last_used=r["last_used"] or 0, cooldown_until=r["cooldown_until"] or 0,
                last_error=r["last_error"] or "", checked_at=r["checked_at"] or 0,
                preview=f"…{tail}",
                account_name=r["account_name"] or "", account_uid=r["account_uid"] or "",
            ))
        return out

    def count(self) -> dict:
        q = self.conn.execute(
            "SELECT status, COUNT(*) c FROM weibo_cookies GROUP BY status").fetchall()
        d = {r["status"]: r["c"] for r in q}
        d["total"] = self.conn.execute(
            "SELECT COUNT(*) c FROM weibo_cookies").fetchone()["c"]
        return d

    # ---------- 调度 ----------
    def _demote_expired(self) -> None:
        """冷却到点的号自动回 active。"""
        now = int(time.time())
        self.conn.execute(
            "UPDATE weibo_cookies SET status='active',cooldown_until=0 "
            "WHERE status='cooldown' AND cooldown_until>0 AND cooldown_until<=?", (now,))
        self.conn.commit()

    def pick(self, exclude: set[int] | None = None) -> tuple[int, str]:
        """取一个可用号：最久未用优先。全池不可用时抛错。"""
        self._demote_expired()
        exclude = exclude or set()
        rows = self.conn.execute(
            "SELECT id,cookie FROM weibo_cookies WHERE status='active' "
            "ORDER BY last_used ASC, id ASC").fetchall()
        for r in rows:
            if r["id"] in exclude:
                continue
            return r["id"], r["cookie"]
        total = self.count()
        if not total.get("total"):
            raise CookiePoolError("Cookie 池是空的，先在页面上加一条")
        raise CookiePoolError(
            f"没有可用号（共 {total.get('total')} 条："
            f"冷却 {total.get('cooldown', 0)}、失效 {total.get('invalid', 0)}）。"
            "换新 Cookie 或手动复活")

    def mark_ok(self, cid: int) -> None:
        self.conn.execute(
            "UPDATE weibo_cookies SET ok_count=ok_count+1,fail_count=0,"
            "last_used=?,last_error='' WHERE id=?", (int(time.time()), cid))
        self.conn.commit()

    def mark_fail(self, cid: int, error: str = "") -> str:
        """记一次失败，返回新状态。"""
        row = self.conn.execute(
            "SELECT fail_count FROM weibo_cookies WHERE id=?", (cid,)).fetchone()
        fails = ((row["fail_count"] if row else 0) or 0) + 1
        now = int(time.time())
        if fails >= MAX_FAILS:
            status, until = "invalid", 0
        else:
            status, until = "cooldown", now + BACKOFF[min(fails - 1, len(BACKOFF) - 1)]
        self.conn.execute(
            "UPDATE weibo_cookies SET fail_count=?,status=?,cooldown_until=?,"
            "last_used=?,last_error=? WHERE id=?",
            (fails, status, until, now, (error or "")[:300], cid))
        self.conn.commit()
        return status

    def mark_checked(self, cid: int, ok: bool, msg: str = "",
                     info: dict | None = None) -> None:
        """体检结果落库。info 里带 screen_name/uid 时顺手记下这号是谁的。"""
        now = int(time.time())
        if ok:
            self.conn.execute(
                "UPDATE weibo_cookies SET checked_at=?,status=CASE WHEN status='invalid' "
                "THEN 'active' ELSE status END,fail_count=0,last_error='' WHERE id=?",
                (now, cid))
            if info:
                name = str(info.get("screen_name") or "")[:60]
                auid = str(info.get("uid") or "")[:30]
                if name or auid:
                    self.conn.execute(
                        "UPDATE weibo_cookies SET account_name=?,account_uid=? WHERE id=?",
                        (name, auid, cid))
        else:
            self.conn.execute(
                "UPDATE weibo_cookies SET checked_at=?,last_error=? WHERE id=?",
                (now, (msg or "")[:300], cid))
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()


def looks_like_auth_failure(msg: str) -> bool:
    m = str(msg)
    return any(h in m for h in AUTH_HINTS)
