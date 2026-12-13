# -*- coding: utf-8 -*-
"""SQLite 状态库：微博去重、链接转存结果、发帖结果，全部可追溯。"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS posts (
    mid          TEXT PRIMARY KEY,
    uid          TEXT NOT NULL,
    created_at   INTEGER,
    text         TEXT,
    source_url   TEXT,
    has_netdisk  INTEGER DEFAULT 0,
    status       TEXT DEFAULT 'new',   -- new|skipped|transferred|posted|failed
    x_tweet_id   TEXT,
    error        TEXT,
    attempts     INTEGER DEFAULT 0,
    fetched_at   INTEGER,
    updated_at   INTEGER,
    content_hash TEXT                  -- 正文+图 的指纹，防同内容换 mid 重复发
);
CREATE INDEX IF NOT EXISTS idx_posts_status ON posts(status);


CREATE TABLE IF NOT EXISTS netdisk_links (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    mid          TEXT NOT NULL,
    provider     TEXT NOT NULL,
    url          TEXT NOT NULL,
    passcode     TEXT,
    transfer_url TEXT,          -- 转存后自己生成的分享链接
    transfer_code TEXT,
    save_fid     TEXT,
    status       TEXT DEFAULT 'pending', -- pending|saved|failed|unsupported
    msg          TEXT,
    updated_at   INTEGER,
    UNIQUE(mid, url)
);
CREATE INDEX IF NOT EXISTS idx_links_mid ON netdisk_links(mid);

CREATE TABLE IF NOT EXISTS kv (
    k TEXT PRIMARY KEY,
    v TEXT
);

-- 源分享链接的内容快照：用来判断「博主往同一个链接里加了东西」
CREATE TABLE IF NOT EXISTS share_snapshots (
    url              TEXT PRIMARY KEY,
    mid              TEXT,
    title            TEXT,
    fingerprint      TEXT,
    file_count       INTEGER DEFAULT 0,
    total_size       INTEGER DEFAULT 0,
    share_updated_at INTEGER DEFAULT 0,
    files_json       TEXT,                 -- 上次列到的扁平清单，算差集用
    status           TEXT DEFAULT 'ok',    -- ok|dead|error
    msg              TEXT,
    first_seen       INTEGER,
    last_checked     INTEGER,
    last_changed     INTEGER
);

-- 每次「建档 / 有更新 / 失效」留一条，页面和日志都能回溯
CREATE TABLE IF NOT EXISTS share_events (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    url        TEXT NOT NULL,
    mid        TEXT,
    kind       TEXT NOT NULL,              -- baseline|updated|dead|error
    detail     TEXT,
    files_json TEXT,
    created_at INTEGER
);
CREATE INDEX IF NOT EXISTS idx_share_events_url ON share_events(url);
"""


class Store:
    def __init__(self, db_path: str):
        self.db_path = str(db_path)
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(db_path, timeout=30)
        self.conn.row_factory = sqlite3.Row
        # watch 常驻 + 管理页会同时读写同一个库：WAL 让读不挡写，busy_timeout 兜住短锁
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA busy_timeout=30000")
        self.conn.executescript(SCHEMA)
        self._migrate()
        self.conn.commit()

    def _migrate(self) -> None:
        """老库补列：CREATE TABLE IF NOT EXISTS 不会给已存在的表加字段。"""
        cols = {r["name"] for r in self.conn.execute("PRAGMA table_info(posts)")}
        if "content_hash" not in cols:
            self.conn.execute("ALTER TABLE posts ADD COLUMN content_hash TEXT")
        self.conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_posts_hash ON posts(content_hash)")
        # 历史行补指纹，否则老帖换 mid 重发时拦不住
        rows = self.conn.execute(
            "SELECT mid, text FROM posts WHERE content_hash IS NULL OR content_hash=''").fetchall()
        for r in rows:
            fp = self.fingerprint(r["text"] or "")
            if fp:
                self.conn.execute("UPDATE posts SET content_hash=? WHERE mid=?", (fp, r["mid"]))
        if rows:
            self.conn.commit()

    # ---------- kv ----------
    def get_kv(self, key: str, default: str = "") -> str:
        row = self.conn.execute("SELECT v FROM kv WHERE k=?", (key,)).fetchone()
        return row["v"] if row else default

    def set_kv(self, key: str, value: str) -> None:
        self.conn.execute(
            "INSERT INTO kv(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v",
            (key, value),
        )
        self.conn.commit()

    # ---------- posts ----------
    def seen(self, mid: str) -> bool:
        return self.conn.execute("SELECT 1 FROM posts WHERE mid=?", (mid,)).fetchone() is not None

    def hash_seen(self, content_hash: str, mid: str = "") -> str:
        """同内容是否已经收过（换 mid 重发 / 转发多条同文）。返回命中的旧 mid，空串表示没撞。"""
        if not content_hash:
            return ""
        row = self.conn.execute(
            "SELECT mid FROM posts WHERE content_hash=? AND mid<>? LIMIT 1",
            (content_hash, mid or "")).fetchone()
        return row["mid"] if row else ""

    @staticmethod
    def fingerprint(text: str, pics: list[str] | None = None) -> str:
        """内容指纹：正文去空白取 sha1；纯图博（正文为空）退化成图片文件名集合。

        只用正文是故意的：同一条资源常被博主删掉重发、或转成多个 mid，
        图片会重新上传换 pid，但文案几乎不变 —— 拿正文当主键才拦得住。
        """
        norm = "".join(str(text or "").split()).lower()
        if norm:
            return hashlib.sha1(norm.encode("utf-8")).hexdigest()[:32]
        tail = "|".join(sorted({u.split("/")[-1].split("?")[0] for u in (pics or [])}))
        if not tail:
            return ""
        return hashlib.sha1(f"#pics#{tail}".encode("utf-8")).hexdigest()[:32]

    def add_post(self, mid: str, uid: str, created_at: int, text: str, source_url: str,
                 has_netdisk: bool, status: str = "new",
                 content_hash: str = "") -> bool:
        """写入一条。命中内容指纹时返回 False（当作重复，不入库）。"""
        now = int(time.time())
        if content_hash:
            dup = self.hash_seen(content_hash, mid)
            if dup:
                return False
        self.conn.execute(
            """INSERT INTO posts(mid,uid,created_at,text,source_url,has_netdisk,status,
                                 fetched_at,updated_at,content_hash)
               VALUES(?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(mid) DO UPDATE SET text=excluded.text, has_netdisk=excluded.has_netdisk,
                 updated_at=excluded.updated_at, content_hash=excluded.content_hash""",
            (mid, uid, created_at, text, source_url, 1 if has_netdisk else 0, status, now, now,
             content_hash),
        )
        self.conn.commit()
        return True

    def set_post_status(self, mid: str, status: str, error: str = "",
                        x_tweet_id: str = "") -> None:
        self.conn.execute(
            """UPDATE posts SET status=?, error=?, x_tweet_id=COALESCE(NULLIF(?,''),x_tweet_id),
               updated_at=?,
               attempts=CASE WHEN ?='failed' THEN attempts+1 ELSE attempts END
               WHERE mid=?""",
            (status, error, x_tweet_id, int(time.time()), status, mid),
        )
        self.conn.commit()

    def latest_mid(self, uid: str) -> str:
        """库里该账号最新的 mid（按微博自身时间序，非抓取序）。"""
        row = self.conn.execute(
            "SELECT mid FROM posts WHERE uid=? ORDER BY created_at DESC, mid DESC LIMIT 1", (uid,)
        ).fetchone()
        return row["mid"] if row else ""

    def bump(self, mid: str) -> None:
        self.conn.execute("UPDATE posts SET created_at=created_at WHERE mid=?", (mid,))
        self.conn.commit()

    # ---------- links ----------
    def add_link(self, mid: str, provider: str, url: str, passcode: str = "") -> int:
        cur = self.conn.execute(
            "INSERT OR IGNORE INTO netdisk_links(mid,provider,url,passcode,updated_at) VALUES(?,?,?,?,?)",
            (mid, provider, url, passcode, int(time.time())),
        )
        self.conn.commit()
        if cur.lastrowid:
            return cur.lastrowid
        row = self.conn.execute("SELECT id FROM netdisk_links WHERE mid=? AND url=?",
                                (mid, url)).fetchone()
        return row["id"] if row else 0

    def set_link_result(self, link_id: int, status: str, msg: str = "",
                        transfer_url: str = "", transfer_code: str = "",
                        save_fid: str = "") -> None:
        self.conn.execute(
            """UPDATE netdisk_links SET status=?, msg=?, transfer_url=COALESCE(NULLIF(?,''),transfer_url),
               transfer_code=COALESCE(NULLIF(?,''),transfer_code),
               save_fid=COALESCE(NULLIF(?,''),save_fid), updated_at=? WHERE id=?""",
            (status, msg, transfer_url, transfer_code, save_fid, int(time.time()), link_id),
        )
        self.conn.commit()

    def links_of(self, mid: str) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM netdisk_links WHERE mid=? ORDER BY id", (mid,)
        ).fetchall()

    def pending_posts(self, limit: int = 20, max_attempts: int = 3,
                      since_ts: int = 0) -> list[sqlite3.Row]:
        """待处理的帖子。since_ts 给定时只取窗口内的，旧积压不参与发布。

        held 也算待处理：它是被节流/停发开关挡下的，不占 attempts，
        下一轮会重新检查闸门，条件一满足就发出去。
        """
        sql = ("SELECT * FROM posts WHERE status IN ('new','failed','held') AND attempts < ?")
        args: list = [max_attempts]
        if since_ts:
            sql += " AND created_at >= ?"
            args.append(since_ts)
        sql += " ORDER BY created_at ASC LIMIT ?"
        args.append(limit)
        return self.conn.execute(sql, tuple(args)).fetchall()

    def expire_posts(self, cutoff: int) -> int:
        """把窗口外还挂在 new/failed/held 的旧帖标成 expired，避免积压某天突然被发出去。

        held 也要一起过期：它只是被停发/节流闸门挡下的，窗口一过就没有再发的意义，
        留在库里会一直挂在待处理列表里。
        """
        if not cutoff:
            return 0
        cur = self.conn.execute(
            """UPDATE posts SET status='expired', error='超出时间窗未处理', updated_at=?
               WHERE status IN ('new','failed','held') AND created_at < ?""",
            (int(time.time()), cutoff))
        self.conn.commit()
        return cur.rowcount or 0


    def stats(self) -> dict:
        out = {}
        for row in self.conn.execute("SELECT status, COUNT(*) c FROM posts GROUP BY status"):
            out[row["status"]] = row["c"]
        return out

    # ---------- 源分享链接更新监听 ----------
    def quark_links(self, limit: int = 20, urls: list[str] | None = None):
        """库里所有夸克源链接（去重按 url，取最早那条 mid）。

        同一 url 可能挂在多条微博下（博主重复发），按 url 去重才不会把
        同一个分享扫好几遍。
        """
        sql = ("SELECT url, MIN(mid) mid, MAX(passcode) passcode, "
               "MAX(status) status, MAX(transfer_url) transfer_url "
               "FROM netdisk_links WHERE provider='quark'")
        args: list = []
        if urls:
            sql += f" AND url IN ({','.join('?' * len(urls))})"
            args.extend(urls)
        sql += " GROUP BY url ORDER BY MAX(updated_at) DESC LIMIT ?"
        args.append(limit)
        return self.conn.execute(sql, tuple(args)).fetchall()

    def get_snapshot(self, url: str):
        return self.conn.execute(
            "SELECT * FROM share_snapshots WHERE url=?", (url,)).fetchone()

    def upsert_snapshot(self, url: str, mid: str = "", title: str = "",
                        fingerprint: str = "", file_count: int = 0,
                        total_size: int = 0, share_updated_at: int = 0,
                        status: str = "ok", msg: str = "",
                        files: list[dict] | None = None) -> None:
        now = int(time.time())
        old = self.get_snapshot(url)
        files_json = json.dumps(files or [], ensure_ascii=False) if files is not None else None
        if old is None:
            self.conn.execute(
                """INSERT INTO share_snapshots(url,mid,title,fingerprint,file_count,
                       total_size,share_updated_at,files_json,status,msg,
                       first_seen,last_checked,last_changed)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (url, mid, title, fingerprint, file_count, total_size,
                 share_updated_at, files_json or "[]", status, msg, now, now, now))
        else:
            changed = (old["fingerprint"] != fingerprint) or (old["status"] != status)
            self.conn.execute(
                """UPDATE share_snapshots SET mid=COALESCE(NULLIF(?,''),mid),
                     title=COALESCE(NULLIF(?,''),title), fingerprint=?, file_count=?,
                     total_size=?, share_updated_at=?, status=?, msg=?,
                     files_json=COALESCE(?,files_json),
                     last_checked=?, last_changed=CASE WHEN ? THEN ? ELSE last_changed END
                   WHERE url=?""",
                (mid, title, fingerprint, file_count, total_size, share_updated_at,
                 status, msg, files_json, now, 1 if changed else 0, now, url))
        self.conn.commit()

    def add_share_event(self, url: str, mid: str, kind: str, detail: str = "",
                        files: list[dict] | None = None) -> None:
        self.conn.execute(
            """INSERT INTO share_events(url,mid,kind,detail,files_json,created_at)
               VALUES(?,?,?,?,?,?)""",
            (url, mid, kind, detail,
             json.dumps(files or [], ensure_ascii=False), int(time.time())))
        self.conn.commit()

    def share_events(self, limit: int = 30, url: str = "") -> list[sqlite3.Row]:
        sql = "SELECT * FROM share_events"
        args: list = []
        if url:
            sql += " WHERE url=?"
            args.append(url)
        sql += " ORDER BY id DESC LIMIT ?"
        args.append(limit)
        return self.conn.execute(sql, tuple(args)).fetchall()

    def share_snapshots(self, limit: int = 50) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM share_snapshots ORDER BY last_checked DESC LIMIT ?",
            (limit,)).fetchall()

    def close(self) -> None:
        self.conn.close()
