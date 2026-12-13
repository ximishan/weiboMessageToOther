# -*- coding: utf-8 -*-
"""浏览器桥接发帖：pipeline 把任务写进队列，跑在 x.com 页面里的油猴脚本取走并点发送。

为什么不走 API：Chrome 138 起 cookie 是 v20 App-Bound 加密，外部进程读不出
auth_token / ct0；而页面里本来就有完整登录态，点一下 Post 按钮比复刻一整套
签名请求省事得多，也不怕 queryId 过期。

分工：
    pipeline ──push──> x_jobs 表 <──claim/finish── 油猴脚本（x.com 页面内）
    pipeline ──wait──> 轮询同一张表拿回执

脚本没装 / 没登录时任务会超时，post() 返回 ok=False 并带上原因，
pipeline 照旧把这条标成 failed，不会假装发成功。
"""
from __future__ import annotations

import logging
import time
from pathlib import Path

from .xqueue import XQueue

log = logging.getLogger("pipeline")


class BrowserPoster:
    """接口与 XPoster 对齐：check() / post() / reply()。"""

    mode = "browser"

    def __init__(self, cfg: dict):
        self.cfg = cfg
        x = cfg.get("x") or {}
        self.opt = x.get("browser") or {}
        self.db = cfg["runtime"]["db"]
        self.timeout = int(self.opt.get("timeout", 180))
        self.queue = XQueue(self.db)

    # ---------- 体检 ----------
    def check(self) -> tuple[bool, str]:
        """队列可写就算配置完整；脚本是否在线只做提示，不拦发帖。"""
        try:
            st = self.queue.stats()
        except Exception as e:
            return False, f"队列不可用: {e}"
        age = st.get("beat_age", -1)
        if age < 0:
            return True, "browser 模式：队列就绪（油猴脚本还没心跳过，装上后自动生效）"
        if age > 300:
            return True, f"browser 模式：脚本已 {age}s 没心跳，可能标签页关了"
        return True, "browser 模式：脚本在线"

    # ---------- 发帖 ----------
    def post(self, text: str, images: list[Path] | None = None,
             mid: str = "") -> dict:
        return self._run(text, images, reply_to="", mid=mid)

    def reply(self, tweet_id: str, text: str) -> dict:
        if not tweet_id:
            return {"ok": False, "error": "没有可回复的推文 ID", "mode": self.mode}
        return self._run(text, None, reply_to=tweet_id)

    def _run(self, text: str, images: list[Path] | None, reply_to: str,
             mid: str = "") -> dict:
        imgs = [str(p) for p in (images or []) if Path(p).is_file()][:4]
        old = self.queue.active_for(mid) if (mid and not reply_to) else None
        if old:
            # 同一条微博已有没发出去的任务：等它，别再排一条
            jid = int(old["id"])
            log.info("mid=%s 已有未完成任务 x_job=%s（%s），不重复入队",
                     mid, jid, old["status"])
        else:
            jid = self.queue.push(text, imgs, mid=mid, reply_to=reply_to)
            log.info("已入队 x_job=%s（%d 图%s），等浏览器脚本发送",
                     jid, len(imgs), f"，回复 {reply_to}" if reply_to else "")
        d = self.queue.wait(jid, timeout=self.timeout)
        st = d.get("status")
        if st == "done":
            url = d.get("result_url") or ""
            tid = url.rstrip("/").split("/")[-1] if "/status/" in url else ""
            return {"ok": True, "tweet_id": tid, "url": url,
                    "mode": "browser", "job_id": jid}
        if st == "timeout":
            msg = (f"浏览器脚本 {self.timeout}s 内没回执（job={jid}）。"
                   "确认 x.com 标签页开着、油猴脚本已启用、账号已登录")
        else:
            msg = d.get("error") or "脚本回报失败"
        return {"ok": False, "error": msg, "mode": "browser", "job_id": jid,
                "status": st}

    def stats(self) -> dict:
        return self.queue.stats()

    def close(self) -> None:
        self.queue.close()
