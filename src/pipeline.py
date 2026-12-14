# -*- coding: utf-8 -*-
"""主流水线：抓微博 → 提链接 → 下图片 → 转存网盘 → 发 X。"""
from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass
from pathlib import Path

from . import compose, linkx, netdisk, sdoc, titles
from . import cfg as C
from .cookiepool import CookiePool, CookiePoolError
from .media import MediaDownloader, cleanup_empty
from .netdisk import Netdisk
from .quark import QuarkError
from .pkwatch import apply_events_any, make_watcher
from .store import Store
from .weibo import Post, WeiboAuthError, WeiboClient, parse_time
from .xpost import make_poster

log = logging.getLogger("pipeline")

# 正文里出现这些串才值得入库（省掉无资源的日常帖）
NETDISK_HINT = ("pan.quark.cn", "pan.baidu.com", "aliyundrive", "alipan.com",
                "drive.uc.cn", "115.com", "cloud.189.cn", "pan.xunlei.com",
                "123pan.com", "caiyun.139.com", "share.weiyun.com", "t.cn",
                "sdocapp.com")     # 汇总帖正文只有文档链接，资源在文档里


@dataclass
class Result:
    mid: str
    status: str
    detail: str = ""
    tweet_url: str = ""


class Pipeline:
    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.store = Store(cfg["runtime"]["db"])
        # Cookie 池：池子里有号就用池子，没有则回落到 config.weibo.cookie
        self.pool = CookiePool(cfg["runtime"]["db"])
        pooled = self.pool.count().get("total", 0) > 0
        self.wb = WeiboClient(
            cookie="" if pooled else cfg["weibo"].get("cookie", ""),
            uid=(cfg["weibo"].get("uid") or "").strip(),
            min_interval=float(cfg["weibo"].get("min_interval", 1.2)),
            pool=self.pool if pooled else None,
        )
        if pooled:
            log.info("Cookie 池已启用：%s", self.pool.count())
        self.media = MediaDownloader(cfg)
        self.net = Netdisk(cfg)
        self.quark = self.net.quark
        self.watcher = make_watcher(cfg, self.store, self.quark)
        self.x = make_poster(cfg)

    # ---------------- 抓取 ----------------
    def collect(self) -> list[Post]:
        """遍历 config.weibo.uids 里的全部账号，逐个拉时间线。

        单账号失败（私密/注销/被墙）只跳过它自己，不拖垮整轮；
        Cookie 失效是全局问题，直接上抛让 watch 去休眠等人工更新。
        """
        w = self.cfg["weibo"]
        uids = C.weibo_uids(self.cfg)
        if not uids:
            raise RuntimeError("config.weibo.uids 未配置：填微博数字 UID 或 'uid:xxx' 主页地址")

        max_parse = int(w.get("max_parse", 30))
        # 时间窗是唯一判据：只抓发布时间在 [now - max_age_minutes, now] 里的微博。
        # 例：max_age_minutes=10、现在 20:30 → 只认 20:20 之后发的帖，更早的一律不抓。
        # 0 或负数 = 不限制（会把整页历史都当新帖，慎用）。
        max_age = float(w.get("max_age_minutes", 10) or 0)
        cutoff = int(time.time() - max_age * 60) if max_age > 0 else 0
        if cutoff:
            log.info("抓取窗口：%s ~ %s（最近 %g 分钟）",
                     time.strftime("%H:%M:%S", time.localtime(cutoff)),
                     time.strftime("%H:%M:%S"), max_age)
        else:
            log.warning("max_age_minutes=0：未启用时间窗，将按「库里没见过的 mid」抓取")
        new_posts: list[Post] = []
        for uid in uids:
            # Referer 按账号走，服务端会据此判断来源页，串号容易被判异常
            self.wb.s.headers["Referer"] = f"https://weibo.com/u/{uid}"
            try:
                got = self._collect_one(uid, max_parse, cutoff)
            except WeiboAuthError:
                raise
            except Exception as e:                     # 单个账号异常不影响其它账号
                log.warning("账号 %s 抓取失败：%s: %s", uid, type(e).__name__, e)
                continue
            new_posts.extend(got)
            log.info("账号 %s 新增 %d 条", uid, len(got))

        new_posts.sort(key=lambda p: p.created_at)
        log.info("抓取完成：%d 个账号，新增 %d 条", len(uids), len(new_posts))
        return new_posts

    def _collect_one(self, uid: str, max_parse: int, cutoff: int = 0) -> list[Post]:
        """抓单个账号：**严格按时间窗**取帖。

        规则只有一条 —— 微博发布时间必须落在 [cutoff, now] 里（cutoff = now - N 分钟）。
        窗口外的帖一律不抓、不入库、不进队列，所以「库里没见过的 mid」也不再等于要发：
        第一次跑、换号、脚本离线几天后重新上线，都不会把老帖捞出来补发。
        分页靠 stop_before_ts 截断：翻到第一条比窗口还老的帖就停，不再往下拉历史。
        置顶帖在 timeline() 里已剔除，否则它永远排第一、永远被当最新。
        """
        w = self.cfg["weibo"]
        stats: dict = {}
        # 翻页上限只是兜底；真正决定抓多少的是时间窗，stop_before_ts 一到就停
        pages = max(1, int(w.get("max_pages", 3) or 3))
        log.info("账号 %s：拉取时间线（最多 %d 页，窗口起点 %s）", uid, pages,
                 time.strftime("%H:%M:%S", time.localtime(cutoff)) if cutoff else "不限")
        raw = self.wb.timeline(uid, max_pages=pages, stop_before_ts=cutoff, stats=stats)
        top_skipped = int(stats.get("top_skipped") or 0)
        # 把「接口一条都没返回」和「有帖但都不在时间窗里」分开，日志里一眼看出卡在哪一步
        log.info("账号 %s：接口返回 %d 条（置顶跳过 %d 条）", uid, len(raw), top_skipped)
        if not raw:
            log.info("账号 %s：没有可抓的微博（置顶跳过 %d 条）", uid, top_skipped)
            return []

        # 接口本身就是发布倒序，这里再排一次，防置顶剔除后顺序被动过
        raw.sort(key=lambda mb: parse_time(mb.get("created_at", "")), reverse=True)
        newest_ts = parse_time(raw[0].get("created_at", ""))
        age_min = max(0, int((time.time() - newest_ts) / 60)) if newest_ts else -1
        anchor = (time.strftime("%m-%d %H:%M", time.localtime(newest_ts))
                  if newest_ts else "时间未知")

        def ts_of(mb: dict) -> int:
            return parse_time(mb.get("created_at", ""))

        # 窗口外的一律丢弃（ts=0 的时间未知帖也丢：宁可不发，也不发一条说不清年龄的帖）
        if cutoff:
            out_of_window = [mb for mb in raw if ts_of(mb) < cutoff]
            raw = [mb for mb in raw if ts_of(mb) >= cutoff]
            if out_of_window:
                log.info("账号 %s：窗口外丢弃 %d 条（早于 %s）",
                         uid, len(out_of_window),
                         time.strftime("%H:%M", time.localtime(cutoff)))
        if not raw:
            log.info("账号 %s：最近 %g 分钟内没有新微博（最新一条 %s，%s 分钟前）",
                     uid, float(w.get("max_age_minutes", 10) or 0), anchor, age_min)
            return []

        # 窗口内还要去重：同一 mid 不重复处理（上一轮已抓过的）
        unseen = [mb for mb in raw
                  if str(mb.get("mid") or "") and not self.store.seen(str(mb.get("mid")))]
        # raw 已是发布倒序，unseen 保持这个顺序：先出「他最新发布的那条」，
        # 积压的老帖排在后面慢慢补，不能反过来先补旧的、让最新那条一直排队。

        # 窗口内的新帖全要：不再用 max_new_per_round 砍成「每轮只发最新 1 条」。
        # 时间窗已经是更严格的闸门（10 分钟窗 + 2 分钟轮询，窗口里最多也就几条）。
        if not unseen:
            log.info("账号 %s：窗口内 %d 条全部已处理过", uid, len(raw))
            return []

        log.info("账号 %s：最新发布 %s（%d 分钟前），置顶跳过 %d 条，窗口内新帖 %d 条",
                 uid, anchor, age_min, top_skipped, len(unseen))

        out: list[Post] = []
        for mb in unseen[:max_parse]:
            mid = str(mb.get("mid") or "")
            try:
                p = self.wb.to_post(mb, fetch_long=True, fetch_comments=False)
            except WeiboAuthError:
                raise
            except Exception as e:                     # 单条解析失败不影响整批
                log.warning("解析失败 mid=%s: %s", mid, e)
                continue
            if not p.uid:                              # 兜底：接口偶尔不给 user 段
                p.uid = uid
            out.append(p)
        return out

    # ---------------- 入库 ----------------
    def ingest(self, posts: list[Post]) -> dict:
        """写库。返回计数：new / skipped / duplicate。"""
        only = bool(self.cfg["weibo"].get("only_with_netdisk", True))
        stat = {"new": 0, "skipped": 0, "duplicate": 0}
        for p in posts:
            hay = (p.all_text or "").lower()
            has = any(h in hay for h in NETDISK_HINT)
            status = "new" if (has or not only) else "skipped"
            # 指纹 = 正文 + 图片文件名；同一条被转成多个 mid、或博主删了重发，
            # 都只留第一份，避免同一份资源发两条推
            fp = Store.fingerprint(p.text, p.all_pics)
            if not self.store.add_post(p.mid, p.uid, p.created_at, p.text, p.source_url,
                                       has, status, content_hash=fp):
                stat["duplicate"] += 1
                log.info("重复内容跳过 mid=%s（指纹 %s）", p.mid, fp[:8])
                continue
            stat[status] = stat.get(status, 0) + 1
        if posts:
            log.info("入库：新 %d / 无资源 %d / 重复 %d",
                     stat["new"], stat["skipped"], stat["duplicate"])
        return stat

    # ---------------- 汇总帖展开 ----------------
    @staticmethod
    def _find_doc(post: Post) -> list[str]:
        """找出汇总帖里的文档链接。

        正文里常只有一条 t.cn 短链（url_struct 里才有 long_url），
        两种来源都要看；短链要展开才知道落地是不是文档。
        """
        docs = sdoc.find_doc_urls(post.all_text)
        if docs:
            return docs
        for short in dict.fromkeys(linkx.SHORT.findall(post.all_text or "")):
            real = linkx.expand_short(short)
            if sdoc.is_doc_url(real):
                return [real]
        return []

    def _process_digest(self, mid: str, post: Post, doc_url: str) -> Result:
        """汇总帖：文档里每个条目当一条独立资源走完整流程。

        流程（按用户口径）：
          1. 把文档里的全部条目拉到本地，每个条目落一行 posts（mid = 父mid#序号），
             链接落 netdisk_links —— 就算最后不发，本地也有完整清单可查。
          2. 拿书名号里的剧名跟本地已发布/已转存的内容比：命中就是同一部漫剧，
             直接跳过，不转存。
          3. 没命中的进队列，由 X 侧节流按 3~5 分钟一条慢慢发。
        """
        entries = sdoc.entries_from_url(doc_url)
        if not entries:
            self.store.set_post_status(mid, "skipped", f"汇总文档没解析出条目：{doc_url}")
            return Result(mid, "skipped", "汇总文档为空")

        # 本地已发过的剧名 → mid（书名号里的内容；没书名号的走兜底去噪）
        strict = bool(self.cfg["weibo"].get("digest_strict_titles", False))
        known: dict[str, str] = {}
        for o_mid, o_text in self.store.published_texts():
            k = titles.drama_key(o_text, fallback=not strict)
            if k and k not in known:
                known[k] = o_mid

        cap = int(self.cfg["weibo"].get("digest_max_entries", 0) or 0)   # 0 = 不限
        stat = {"total": len(entries), "no_link": 0, "same_drama": 0, "dup": 0,
                "queued": 0, "deferred": 0}
        done: list[str] = []
        for i, e in enumerate(entries, 1):
            title = (e.get("title") or "").strip()
            raw = [u for u in (e.get("links") or []) if u]
            child = f"{mid}#{i:03d}"
            # 全部条目先落库（原始链接一起存）：这就是「拉到本地」，发不发都能查。
            # 短链不在这里展开 —— 61 条 × 3 个短链就是近两百次请求，
            # 只有真要发的条目才付这个代价。
            fp = Store.fingerprint(title)
            if not self.store.add_post(child, post.uid, post.created_at, title, doc_url,
                                       True, "new", content_hash=fp,
                                       raw_links=json.dumps(raw, ensure_ascii=False)):
                stat["dup"] += 1
                continue
            if not raw:
                self.store.set_post_status(child, "skipped", "条目里没有链接")
                stat["no_link"] += 1
                continue

            # 同一部漫剧（书名号内容一致）→ 不转存、不进队列
            key = titles.drama_key(title, fallback=not strict)
            if key and key in known:
                self.store.set_post_status(
                    child, "skipped", f"同一部漫剧，已由 {known[key]} 发过（剧名「{key}」）")
                stat["same_drama"] += 1
                log.info("汇总条目 %s《%s》与 %s 同剧，跳过转存", child, key, known[key])
                continue
            if key:
                known[key] = child          # 同一份文档里重复出现的也只留第一条

            if cap and len(done) >= cap:
                stat["deferred"] += 1      # 留在库里（new），下一轮接着发
                continue

            # 要发了才展开短链、认网盘、找提取码
            links = linkx.extract_links("\n".join([title] + raw))
            if not links:
                self.store.set_post_status(child, "skipped", "条目里没有可识别的网盘链接")
                stat["no_link"] += 1
                continue
            for l in links:
                self.store.add_link(child, l.provider, l.url, l.passcode)
            r = self.process(child)
            done.append(r.status)
            stat["queued"] += 1
            log.info("汇总条目 %s《%s》→ %s", child, title[:24], r.status)

        self.store.set_post_status(
            mid, "transferred",
            f"汇总展开 {len(entries)} 条：处理 {len(done)} / 同剧跳过 {stat['same_drama']} / "
            f"无链接 {stat['no_link']} / 重复 {stat['dup']} / 留待下轮 {stat['deferred']}")
        log.info("汇总帖 %s 完成：%s，状态分布 %s", mid, stat,
                 {s: done.count(s) for s in set(done)})
        return Result(mid, "digest",
                      f"展开 {len(entries)} 条：处理 {len(done)}，同剧跳过 {stat['same_drama']}，"
                      f"无链接 {stat['no_link']}，重复 {stat['dup']}，留待下轮 {stat['deferred']}")

    # ---------------- 处理单条 ----------------
    def process(self, mid: str) -> Result:
        row = self.store.conn.execute("SELECT * FROM posts WHERE mid=?", (mid,)).fetchone()
        if not row:
            return Result(mid, "missing", "库里没有这条")
        if row["status"] == "posted":
            return Result(mid, "posted", "已发过", row["x_tweet_id"] or "")

        # 汇总帖的子条目（mid 形如 父mid#007）库里就是最终内容，
        # 再去微博接口取一次只会白跑一趟请求；链接也已经在展开时写进 netdisk_links
        if "#" in mid:
            post = self._row_to_post(row)
            links = [linkx.Link(r["provider"], r["url"], r["passcode"] or "")
                     for r in self.store.links_of(mid)]
            if not links:
                # 上一轮只落库没展开（超本轮上限的条目）：现在补展开
                raw = self.store.raw_links_of(mid)
                links = linkx.extract_links("\n".join([post.text] + raw)) if raw else []
                for l in links:
                    self.store.add_link(mid, l.provider, l.url, l.passcode)
        else:
            # 重新取一次详情，保证长文/图片/评论都是最新的
            try:
                mb = self._fetch_mblog(mid)
                post = self.wb.to_post(mb, fetch_long=True, fetch_comments=False) \
                    if mb else self._row_to_post(row)
            except Exception as e:
                log.warning("重取详情失败 mid=%s，用库里快照: %s", mid, e)
                post = self._row_to_post(row)
            links = linkx.extract_links(post.all_text)
            # 正文里没链接时再翻评论（很多博主把网盘放在置顶评论）
            if not links and self.cfg["weibo"].get("fetch_comments", True):
                ctext, clinks = self.wb.comments(
                    mid, post.uid, pages=int(self.cfg["weibo"].get("comment_pages", 2)))
                if ctext or clinks:
                    post.comments_text = ctext
                    post.links = list(dict.fromkeys(post.links + clinks))
                    links = linkx.extract_links(post.all_text)
        if not links:
            # 汇总帖：正文只有一个文档链接，资源全在文档里 —— 拆成子条目逐条走
            docs = self._find_doc(post)
            if docs:
                return self._process_digest(mid, post, docs[0])
            self.store.set_post_status(mid, "skipped", "正文与评论里没有网盘链接")
            return Result(mid, "skipped", "无网盘链接")

        for l in links:
            self.store.add_link(mid, l.provider, l.url, l.passcode)

        # X 停发模式（x.enabled=false）：链接抽完就收工。
        # 后续转存、换链、配图、组文案、入 x_jobs 全部跳过 —— 贴吧那条线直接读
        # netdisk_links 原始链接，转存换链由贴吧工作台自己做，这里做了也是白占盘。
        # 状态用 fetched，不进 pending_posts 的取数集合（new/failed/held/expired），
        # 所以不会每轮被重新捞起来空转。
        if not (self.cfg.get("x") or {}).get("enabled", True):
            self.store.set_post_status(mid, "fetched", "仅抓取：链接已入库，发布交给贴吧")
            log.info("mid=%s 仅抓取，%d 条链接入库供贴吧投喂", mid, len(links))
            return Result(mid, "fetched", f"{len(links)} 条链接入库")

        # 1) 转存：三个盘都转，各自发我方分享，最后一起挂到 X 上
        dry = bool(self.cfg["runtime"].get("dry_run"))
        multi = bool(self.cfg["netdisk"].get("publish_all_pans", True))
        credits: list[dict] = []
        if self.cfg["netdisk"].get("auto_transfer", True) and not dry:
            # 夸克排最前：它最稳（百度非会员会卡文件数、迅雷 sso 12 小时就过期），
            # 排头那条决定了模板里 {share_url} 是谁。
            order = {"quark": 0, "baidu": 1, "xunlei": 2}
            rows = sorted(self.store.links_of(mid),
                          key=lambda r: order.get(r["provider"], 9))
            for l in rows:
                # 发帖失败重试时，链接通常已经是 saved —— 直接复用上次生成的
                # 分享链接，别再转存一遍（重复转存会在网盘里堆同名目录）
                if l["status"] == "saved" and (l["transfer_url"] or ""):
                    credits.append({"provider": l["provider"],
                                    "url": l["transfer_url"],
                                    "code": l["transfer_code"] or ""})
                    if not multi:
                        break
                    continue
                if l["status"] != "pending":
                    continue
                provider = netdisk.provider_of(l["url"])
                if not provider or not self.net.supports(provider):
                    self.store.set_link_result(
                        l["id"], "unsupported",
                        f"{provider or '未知网盘'} 未启用自动转存，需手动处理")
                    continue
                res = self._transfer(mid, l["id"], l["url"], l["passcode"] or "")
                if res.get("share_url"):
                    credits.append({"provider": res.get("provider", provider),
                                    "url": res["share_url"],
                                    "code": res.get("passcode", "")})
                    if not multi:
                        break
                else:
                    log.warning("mid=%s %s 没拿到分享链接，这条盘不出现在帖子里",
                                mid, provider)

        if not credits:
            # 退回原链接 = 把博主自己的分享链接贴到我的 X 上，等于替他引流，
            # 而且百度/迅雷的提取码在正文里常被拆开，发出去就是废链。
            # 默认不这么干：一个自己的分享都没有就跳过这条。
            if self.cfg["netdisk"].get("require_quark", True):
                self.store.set_post_status(
                    mid, "skipped", "没有可用的我方分享链接（其它网盘不自动转存）")
                log.info("跳过 mid=%s：只有 %s，没有可转存的网盘", mid,
                         "/".join(sorted({l["provider"] for l in self.store.links_of(mid)})))
                return Result(mid, "skipped", "没有可转存的网盘")
            first = self.store.links_of(mid)[0]
            credits = [{"provider": first["provider"], "url": first["url"],
                        "code": first["passcode"] or ""}]
            log.info("未拿到自己的分享链接，退回原链接 %s", credits[0]["url"])
        credit = credits[0]

        # 2) 图
        images = []
        if self.cfg["x"].get("attach_images", True):
            images = self.media.grab(mid, post.all_pics)
            log.info("图片 %d 张（mid=%s）", len(images), mid)

        # 3) 文案
        text, trimmed = compose.build(
            post, credit["url"], credit["code"],
            template=self.cfg["x"]["template"],
            tags=self.cfg["x"].get("tags", ""),
            max_weight=int(self.cfg["x"].get("max_weight", 275)),
            credits=credits,
            pan_hints=self.cfg["x"].get("pan_hints") or {},
        )

        if self.cfg["runtime"].get("dry_run"):
            log.info("[dry-run] 文案:\n%s\n图片: %s", text, [str(i) for i in images])
            self.store.set_post_status(mid, "transferred", "dry-run 未发帖")
            return Result(mid, "dry_run", text)

        # 4) 发帖（browser 模式带 mid 去重：脚本不在线时同一条不会在队列里堆一排）
        b = (self.cfg.get("x") or {}).get("browser") or {}
        if getattr(self.x, "mode", "") == "browser":
            # 防封号闸门：停发开关 + 最小间隔 + 每日上限。
            # 被挡下时标 held 而不是 failed —— 不占 attempts，条件一满足下一轮就发。
            if not b.get("auto_post", True):
                self.store.set_post_status(mid, "held", "x.browser.auto_post=false，暂不发帖")
                return Result(mid, "held", "自动发帖已关闭")
            try:
                ok, why = self.x.queue.throttle(
                    int(b.get("min_interval_sec", 180) or 0),
                    int(b.get("daily_max", 20) or 0),
                    int(b.get("max_interval_sec", 0) or 0))
            except Exception:
                ok, why = True, ""
            if not ok:
                self.store.set_post_status(mid, "held", f"节流：{why}")
                log.info("mid=%s 暂缓发帖：%s", mid, why)
                return Result(mid, "held", why)
            resp = self.x.post(text, images, mid=mid)
        else:
            resp = self.x.post(text, images)
        if not resp.get("ok"):
            err = resp.get("error", "未知错误")
            self.store.set_post_status(mid, "failed", err)
            return Result(mid, "failed", err)

        tweet_id = resp.get("tweet_id", "")
        tweet_url = resp.get("url", "")
        # 正文被截断时，把完整资源清单挂到回复里；多盘时把整份网盘清单也补一遍，
        # 免得回复里只有正文、盘链接全靠主帖那几行
        if trimmed and self.cfg["x"].get("reply_link_when_long", True):
            extra = compose.truncate_weighted(compose.clean(post.text), 200)
            block = compose.build_links(credits, self.cfg["x"].get("pan_hints") or {})
            if block:
                extra += f"\n{block}"
            self.x.reply(tweet_id, extra)

        self.store.set_post_status(mid, "posted", "", x_tweet_id=tweet_id)
        return Result(mid, "posted", f"图 {len(images)} 张 / {resp.get('mode')}", tweet_url)

    def _transfer(self, mid: str, link_id: int, url: str, passcode: str) -> dict:
        row = self.store.conn.execute("SELECT text FROM posts WHERE mid=?", (mid,)).fetchone()
        title = compose.first_line(row["text"] if row else "", 30)
        res = self.net.transfer(url, passcode, title=title)
        tag = res.get("provider") or "网盘"
        who = res.get("account") or ""
        if not res.get("ok"):
            self.store.set_link_result(link_id, "failed", str(res.get("msg"))[:300])
            log.warning("%s 转存失败（%s）%s: %s", tag, who or "默认账号", url, res.get("msg"))
            return {}
        # 桥接模式记网盘内绝对路径（增量补转要靠它定位上次那个目录）；
        # CLI 模式那边存的是 fid，这里留空即可，两边互不干扰。
        self.store.set_link_result(link_id, "saved", str(res.get("msg"))[:300],
                                   transfer_url=res.get("share_url", ""),
                                   transfer_code=res.get("passcode", ""),
                                   save_fid=res.get("save_path", "") if res.get("via") == "pankeeper" else "")
        if res.get("share_url"):
            log.info("%s 转存成功（%s）→ %s", tag, who or "默认账号", res["share_url"])
        else:
            log.warning("%s 转存成功但无分享链接（%s）：%s", tag, who or "默认账号",
                        res.get("msg"))
        return res

    def _fetch_mblog(self, mid: str) -> dict | None:
        """单条详情：优先用 mblogid，失败再退数字 id。"""
        row = self.store.conn.execute("SELECT source_url FROM posts WHERE mid=?", (mid,)).fetchone()
        ident = (row["source_url"].rstrip("/").split("/")[-1] if row else "") or mid
        return self.wb.show(ident) or self.wb.show(mid)

    @staticmethod
    def _row_to_post(row) -> Post:
        return Post(mid=row["mid"], uid=row["uid"], created_at=int(row["created_at"] or 0),
                    text=row["text"] or "", source_url=row["source_url"] or "")

    # ---------------- 轮次 ----------------
    def run_once(self, max_posts: int = 10) -> list[Result]:
        results: list[Result] = []
        # 发布只负责发布，不看帖子的发布时间。
        # 时间窗只在抓取阶段生效（max_age_minutes）：决定哪些微博算「新内容」入库。
        # 一旦入库，就按入库先后依次转存、入队、发出去，压多久都照发。
        # 节流由发帖间隔（x.browser.min/max_interval_sec）控制，不再靠时间窗砍队列。
        new_posts = self.collect()
        self.ingest(new_posts)
        rows = self.store.pending_posts(limit=max_posts)

        if not rows:
            auto = (self.cfg.get("x", {}).get("browser") or {}).get("auto_post", True)
            log.info("没有待处理帖子 → 本轮不转存、不入队、不发帖（自动发帖=%s）",
                     "开" if auto else "关")
        for row in rows:
            try:
                r = self.process(row["mid"])
            except WeiboAuthError as e:
                log.error("微博 Cookie 失效，本轮中止：%s", e)
                raise
            except Exception as e:                    # 单条失败不拖垮整轮
                log.exception("处理失败 mid=%s", row["mid"])
                self.store.set_post_status(row["mid"], "failed", f"{type(e).__name__}: {e}")
                r = Result(row["mid"], "failed", str(e))
            results.append(r)
            log.info("帖子 mid=%s → %s：%s", row["mid"], r.status, r.detail)
            time.sleep(1.0)
        cleanup_empty(self.media.dir)
        return results

    # ---------------- 源分享更新监听 ----------------
    def scan_shares(self, limit: int = 10, apply: bool = False) -> list[dict]:
        """扫源分享链接有没有更新；apply=True 时把新增文件补进上次转存目录。

        补转只走 saveas-update（服务端增量），不会把整个分享重转一遍 ——
        重转会在网盘里堆同名目录，之前已经踩过这个坑。
        """
        events = self.watcher.scan(limit=limit)
        if apply:
            apply_events_any(self.watcher, self.store, events)
        return events

    def _maybe_scan_shares(self) -> None:
        """按 share_watch.interval_minutes 限频扫一遍源分享更新。

        限频放 kv 里而不是内存：web / watch 两个进程各跑各的，
        用库里的时间戳才能保证「30 分钟一次」是真的一次。
        """
        sw = self.cfg.get("share_watch") or {}
        if not sw.get("enabled", False):
            return
        gap = int(sw.get("interval_minutes", 30) or 30) * 60
        now = int(time.time())
        try:
            last = int(self.store.get_kv("share_watch_last", "0") or 0)
        except ValueError:
            last = 0
        if gap > 0 and now - last < gap:
            return
        self.store.set_kv("share_watch_last", str(now))
        try:
            evs = self.scan_shares(limit=int(sw.get("max_per_round", 6) or 6),
                                   apply=bool(sw.get("auto_apply", False)))
        except Exception:
            log.exception("分享更新扫描失败")
            return
        upd = [e for e in evs if e.get("kind") == "updated"]
        bad = [e for e in evs if e.get("kind") in ("dead", "error")]
        log.info("分享更新扫描：%d 条链接，更新 %d，异常 %d", len(evs), len(upd), len(bad))

    def watch(self) -> None:
        import random
        interval = int(self.cfg["runtime"].get("poll_interval", 120))
        jitter = int(self.cfg["runtime"].get("jitter", 10))
        window = float(self.cfg["weibo"].get("max_age_minutes", 10) or 0)
        # 管理页「开始任务」按钮写这个文件来打断休眠，立即跑下一轮
        wake = C.data_root(self.cfg) / "run_now.flag"
        log.info("开始轮询：每 %ds（抖动 %ds）一轮，只处理最近 %g 分钟的内容",
                 interval, jitter, window)
        last = (self.cfg.get("runtime") or {}).get("last_task") or {}
        if last.get("uid"):
            log.info("自动恢复上次任务：UID=%s（%s）", last.get("uid"), last.get("url") or "—")
        while True:
            # 每轮重读配置：管理页改了间隔 / 时间窗 / 请求间隔，下一轮就生效
            try:
                if self.refresh():
                    ni = int(self.cfg["runtime"].get("poll_interval", interval))
                    nw = float(self.cfg["weibo"].get("max_age_minutes", window) or 0)
                    if ni != interval or nw != window:
                        log.info("配置已更新：间隔 %ds → %ds，时间窗 %g → %g 分钟",
                                 interval, ni, window, nw)
                    interval, window = ni, nw
                    jitter = int(self.cfg["runtime"].get("jitter", jitter))
            except Exception as e:                     # 配置写坏了也别停轮询
                log.warning("重读配置失败，沿用上一版：%s", e)

            try:
                if wake.exists():
                    wake.unlink(missing_ok=True)
                    log.info("管理页触发立即抓取，提前开始本轮")
            except Exception:
                pass

            started = time.time()
            try:
                res = self.run_once()
                log.info("本轮完成：%s", {r.status for r in res} if res else "无新内容")
                self._maybe_scan_shares()
            except WeiboAuthError as e:
                log.error("Cookie 失效，暂停轮询直到人工更新：%s", e)
                time.sleep(1800)
                continue
            except Exception:
                log.exception("本轮异常，%ds 后重试", interval)

            # 休眠分片：每 10 秒看一眼配置，改小间隔不用等满旧周期
            nap = interval + random.randint(0, jitter)
            log.info("休眠 %ds", nap)
            target = started + nap
            while True:
                left = target - time.time()
                if left <= 0:
                    break
                # 每秒看一次唤醒文件：点了「开始任务」不用干等 120 秒
                try:
                    if wake.exists():
                        wake.unlink(missing_ok=True)
                        log.info("收到立即抓取信号，跳过剩余休眠")
                        break
                except Exception:
                    pass
                time.sleep(min(1.0, left))
                try:
                    ni = int(C.load()["runtime"].get("poll_interval", interval))
                except Exception:
                    continue
                if ni != interval:
                    log.info("休眠中检测到间隔变更 %ds → %ds，立即按新间隔排下一轮",
                             interval, ni)
                    interval = ni
                    target = time.time() + interval

    def refresh(self) -> bool:
        """重新读 config.json，把能热更的参数搬进来。

        watch 每轮开头调一次，所以管理页改「轮询间隔 / 时间窗 / 请求间隔」后
        下一轮就生效，不用重启进程。库和媒体目录换了才需要重开连接。
        """
        new = C.load()
        old = self.cfg
        self.cfg = new
        self.wb.min_interval = float(new["weibo"].get("min_interval", 1.2))
        # Quark / XPoster 在构造时就把 target_dir_fid、cookie 读进了实例，
        # 只换 self.cfg 不会生效 —— 配置里这两块变了就得重建实例，
        # 否则管理页改了「转存目录」下一轮照样存进老地方。
        if (new.get("netdisk") or {}) != (old.get("netdisk") or {}):
            self.net = Netdisk(new)
            self.quark = self.net.quark
            log.info("网盘配置变更 → 目标目录 FID=%s",
                     (new.get("netdisk") or {}).get("target_dir_fid") or "根目录")
        if ((new.get("netdisk") or {}) != (old.get("netdisk") or {})
                or (new.get("share_watch") or {}) != (old.get("share_watch") or {})):
            # 监听器持有 Quark 实例和深度/节流参数，两块配置任一变化都要重建
            self.watcher = make_watcher(new, self.store, self.quark)
        if (new.get("x") or {}) != (old.get("x") or {}):
            # browser 模式持有队列连接，重建前先放掉旧的，免得每轮漏一个句柄
            try:
                self.x.close()
            except Exception:
                pass
            self.x = make_poster(new)
            log.info("X 配置变更，已重建发帖客户端")
        mdir = Path(new["media"]["dir"])
        if str(mdir) != str(self.media.dir):
            mdir.mkdir(parents=True, exist_ok=True)
            self.media.dir = mdir
            log.info("媒体目录变更 → %s", mdir)
        db = str(new["runtime"]["db"])
        if db != self.store.db_path:
            self.store.close()
            self.pool.close()
            self.store = Store(db)
            self.pool = CookiePool(db)
            # 监听器握着旧库的连接，换库必须一起重建
            self.watcher = make_watcher(new, self.store, self.quark)
            log.info("数据库路径变更 → %s", db)
        return new != old

    def close(self) -> None:
        try:
            self.x.close()      # browser 模式要放掉队列连接
        except Exception:
            pass
        try:
            self.net.pk.close()  # 网盘管家桥接子进程
        except Exception:
            pass
        self.store.close()

