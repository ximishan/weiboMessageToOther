# -*- coding: utf-8 -*-
"""X 发帖任务队列（浏览器桥接用）。

思路：不去解密 Chrome 的 cookie，而是把「要发什么」写进库，
由跑在 x.com 页面里的油猴脚本取走、用页面自带登录态点发送，再把结果写回来。
脚本和 pipeline 通过同一个 SQLite 文件通信（WAL，读不挡写）。

状态机：
    pending ──(脚本 claim)──> claimed ──(脚本回执)──> done | failed
    claimed 超过 stale 秒没回执 → 自动退回 pending（脚本崩了/页面被关）
"""
from __future__ import annotations

import json
import random
import sqlite3
import time
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS x_jobs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    mid         TEXT,
    text        TEXT NOT NULL,
    images      TEXT DEFAULT '[]',
    reply_to    TEXT DEFAULT '',
    status      TEXT DEFAULT 'pending',   -- pending|claimed|done|failed
    result_url  TEXT,
    error       TEXT,
    created_at  INTEGER,
    updated_at  INTEGER
);
CREATE INDEX IF NOT EXISTS idx_xjobs_status ON x_jobs(status);

CREATE TABLE IF NOT EXISTS x_heartbeat (
    k TEXT PRIMARY KEY,
    v TEXT
);
"""


class XQueue:
    def __init__(self, db_path: str):
        self.db_path = str(db_path)
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        # isolation_level=None：自己管事务。claim() 要用 BEGIN IMMEDIATE 抢锁，
        # 默认的隐式事务会让显式 BEGIN 报「cannot start a transaction within a transaction」。
        self.conn = sqlite3.connect(self.db_path, timeout=30, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA busy_timeout=30000")
        self.conn.executescript(SCHEMA)
        self.conn.commit()

    # ---------- 写入 ----------
    def push(self, text: str, images: list[str] | None = None,
             mid: str = "", reply_to: str = "") -> int:
        now = int(time.time())
        cur = self.conn.execute(
            "INSERT INTO x_jobs(mid,text,images,reply_to,status,created_at,updated_at)"
            " VALUES(?,?,?,?, 'pending', ?, ?)",
            (mid, text, json.dumps([str(p) for p in (images or [])]), reply_to or "",
             now, now))
        self.conn.commit()
        return int(cur.lastrowid)

    def _gap_for(self, last_ts: int, lo: int, hi: int) -> int:
        """这一条要等多久。lo~hi 之间随机，但同一条发出去之前不许重抽。

        重抽的话每次轮询都会摇到 lo，等于固定按最小间隔发；
        绑定到「上一条的完成时间」上，才是真的 3~5 分钟随机。
        """
        hi = max(lo, int(hi or 0))
        row = self.conn.execute(
            "SELECT v FROM x_heartbeat WHERE k='gap'").fetchone()
        cur = row["v"] if row else ""
        if cur.startswith(f"{last_ts}:"):
            try:
                return int(cur.split(":", 1)[1])
            except ValueError:
                pass
        gap = random.randint(lo, hi) if hi > lo else lo
        self.conn.execute(
            "INSERT INTO x_heartbeat(k,v) VALUES('gap',?) "
            "ON CONFLICT(k) DO UPDATE SET v=excluded.v", (f"{last_ts}:{gap}",))
        self.conn.commit()
        return gap

    def throttle(self, min_gap: int, daily_max: int, max_gap: int = 0) -> tuple[bool, str]:
        """发送节流：距上一条不足间隔、或今天已发满 daily_max 条就不给任务。

        这是防封号的主要闸门，挡在脚本取任务之前 —— 脚本只是轮询，服务端不给 job
        它就什么都不做，比在脚本里加冷却可靠（脚本可能被更新/换浏览器）。

        min_gap~max_gap 是「两条之间隔多久」的随机区间（秒）。传 max_gap=0 就是固定间隔。
        """
        now = int(time.time())
        if daily_max > 0:
            lt = time.localtime(now)
            day0 = int(time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 0, 0, 0, 0, 0, -1)))
            n = self.conn.execute(
                "SELECT COUNT(*) FROM x_jobs WHERE status='done' AND updated_at>=?",
                (day0,)).fetchone()[0]
            if n >= daily_max:
                return False, f"今天已发 {n} 条，达到上限 {daily_max}"
        if min_gap > 0:
            row = self.conn.execute(
                "SELECT updated_at FROM x_jobs WHERE status='done'"
                " ORDER BY updated_at DESC LIMIT 1").fetchone()
            if row and row["updated_at"]:
                last = int(row["updated_at"])
                need = self._gap_for(last, int(min_gap), int(max_gap or 0))
                if now - last < need:
                    return False, f"距上一条仅 {now - last}s，本条需满 {need}s"
        return True, ""

    def active_for(self, mid: str) -> dict | None:
        """这条微博是否还有没发出去的任务。

        浏览器脚本不在线时任务会一直挂在 pending，pipeline 每轮重试都会再 push 一条，
        同一条微博就在队列里堆一排 —— 等脚本上线时一次性全发出去。
        入队前先查一次，有就直接等那条。
        """
        if not mid:
            return None
        row = self.conn.execute(
            "SELECT * FROM x_jobs WHERE mid=? AND status IN ('pending','claimed')"
            " ORDER BY id DESC LIMIT 1", (str(mid),)).fetchone()
        return dict(row) if row else None

    # ---------- 脚本侧 ----------
    def _requeue_stale(self, stale: int) -> int:
        """claimed 太久没回执的退回 pending，避免一条任务卡死整条流水线。"""
        cut = int(time.time()) - max(30, int(stale))
        cur = self.conn.execute(
            "UPDATE x_jobs SET status='pending', updated_at=? "
            "WHERE status='claimed' AND updated_at < ?", (int(time.time()), cut))
        self.conn.commit()
        return cur.rowcount

    def release_all(self) -> int:
        """停止任务时把已取走（claimed）的任务放回 pending，一条都不丢。"""
        cur = self.conn.execute(
            "UPDATE x_jobs SET status='pending', updated_at=? WHERE status='claimed'",
            (int(time.time()),))
        self.conn.commit()
        return cur.rowcount

    def claim(self, stale: int = 240) -> dict | None:
        """原子取一条 pending。BEGIN IMMEDIATE 保证两个标签页不会抢到同一条。"""
        self._requeue_stale(stale)
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            row = self.conn.execute(
                "SELECT * FROM x_jobs WHERE status='pending' ORDER BY id LIMIT 1").fetchone()
            if not row:
                self.conn.execute("COMMIT")
                return None
            cur = self.conn.execute(
                "UPDATE x_jobs SET status='claimed', updated_at=? WHERE id=? AND status='pending'",
                (int(time.time()), row["id"]))
            self.conn.execute("COMMIT")
        except Exception:
            self.conn.execute("ROLLBACK")
            raise
        if cur.rowcount != 1:      # 抢锁期间被别的连接先拿走
            return None
        job = dict(row)
        job["status"] = "claimed"
        job["images"] = json.loads(job.get("images") or "[]")
        return job

    def finish(self, job_id: int, ok: bool, url: str = "", error: str = "") -> None:
        self.conn.execute(
            "UPDATE x_jobs SET status=?, result_url=?, error=?, updated_at=? WHERE id=?",
            ("done" if ok else "failed", url or "", (error or "")[:500],
             int(time.time()), int(job_id)))
        self.conn.commit()

    def beat(self) -> None:
        self.conn.execute(
            "INSERT INTO x_heartbeat(k,v) VALUES('ts',?) "
            "ON CONFLICT(k) DO UPDATE SET v=excluded.v", (str(int(time.time())),))
        self.conn.commit()

    def last_beat(self) -> int:
        row = self.conn.execute("SELECT v FROM x_heartbeat WHERE k='ts'").fetchone()
        try:
            return int(row["v"]) if row else 0
        except (TypeError, ValueError):
            return 0

    # ---------- 流水线侧 ----------
    def get(self, job_id: int) -> dict | None:
        row = self.conn.execute("SELECT * FROM x_jobs WHERE id=?", (int(job_id),)).fetchone()
        if not row:
            return None
        d = dict(row)
        d["images"] = json.loads(d.get("images") or "[]")
        return d

    def wait(self, job_id: int, timeout: int = 180, poll: float = 2.0) -> dict:
        """等脚本回执。超时返回 status='timeout'，由调用方决定重试还是失败。"""
        end = time.time() + max(5, int(timeout))
        while time.time() < end:
            d = self.get(job_id)
            if d and d["status"] in ("done", "failed"):
                return d
            time.sleep(poll)
        d = self.get(job_id) or {"id": job_id, "status": "timeout"}
        if d.get("status") not in ("done", "failed"):
            d["status"] = "timeout"
        return d

    def stats(self) -> dict:
        rows = self.conn.execute(
            "SELECT status, COUNT(*) n FROM x_jobs GROUP BY status").fetchall()
        out = {r["status"]: r["n"] for r in rows}
        out["last_beat"] = self.last_beat()
        out["beat_age"] = int(time.time()) - self.last_beat() if self.last_beat() else -1
        return out

    def recent(self, limit: int = 10, offset: int = 0) -> list[dict]:
        rows = self.conn.execute(
            "SELECT id,mid,status,substr(text,1,60) text,result_url,error,created_at,updated_at"
            " FROM x_jobs ORDER BY id DESC LIMIT ? OFFSET ?",
            (int(limit), int(offset))).fetchall()
        return [dict(r) for r in rows]

    def clear(self, keep_done: bool = True) -> int:
        sql = "DELETE FROM x_jobs WHERE status IN ('pending','claimed')"
        if not keep_done:
            sql = "DELETE FROM x_jobs"
        cur = self.conn.execute(sql)
        self.conn.commit()
        return cur.rowcount

    def close(self) -> None:
        try:
            self.conn.close()
        except Exception:
            pass
