# -*- coding: utf-8 -*-
"""微博抓取（weibo.com PC 端 ajax 接口）。

为什么不用 m.weibo.cn：
  手机端容器接口现在只认 wap 会话，weibo.com 的 SUB 拿过去会返回 ok:-100；
  而 PC 端 ajax 用同一份 SUB 直接可用，还多给 url_struct.long_url（真实落地地址）。

用到的端点：
  /ajax/profile/info            用户资料
  /ajax/statuses/mymblog        时间线（page 分页）
  /ajax/statuses/longtext       长文全文（id 传数字 id 或 mblogid 均可）
  /ajax/statuses/show           单条详情
  /ajax/statuses/buildComments  评论（网盘链接常只在评论里）

正文里的外链在 text 里是 <a href="https://weibo.cn/sinaurl?u=<enc>">网页链接</a>，
真实地址藏在 u / toasturl 参数；url_struct 里还有一份 long_url。两处都取。
"""
from __future__ import annotations

import html
import re
import time
from dataclasses import dataclass, field
from datetime import datetime
from urllib.parse import parse_qs, unquote, urlparse

import requests

PC_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)

TAG_RE = re.compile(r"<[^>]+>")
IMG_ALT_RE = re.compile(r'<img[^>]*alt="([^"]*)"[^>]*>', re.I)
A_RE = re.compile(r'<a\b[^>]*href="([^"]*)"[^>]*>(.*?)</a>', re.I | re.S)
SPACE_RE = re.compile(r"[ \t\u00a0]+")
SINAURL_RE = re.compile(r"^https?://(?:m\.)?weibo\.cn/sinaurl\?(?:.*?)(?:u|toasturl)=([^&]+)")
SHORT_HOST = ("t.cn", "url.cn")
# 正文里以超链接形式出现的网盘域名：必须把 href 提出来，不能只留「网页链接」四个字
NETDISK_HOSTS = ("pan.quark.cn", "drive.uc.cn", "pan.baidu.com", "yun.baidu.com",
                 "aliyundrive.com", "alipan.com", "cloud.189.cn", "caiyun.139.com",
                 "share.weiyun.com", "123pan.com", "123684.com", "123865.com",
                 "pan.xunlei.com", "115.com", "115cdn.com")


class WeiboError(RuntimeError):
    pass


class WeiboAuthError(WeiboError):
    """Cookie 失效，需要人工更新 SUB。"""


@dataclass
class Post:
    mid: str
    uid: str
    created_at: int
    text: str                                   # 已清洗正文（外链 URL 已剥离）
    source_url: str
    pics: list[str] = field(default_factory=list)
    videos: list[str] = field(default_factory=list)
    repost_text: str = ""
    repost_pics: list[str] = field(default_factory=list)
    comments_text: str = ""
    links: list[str] = field(default_factory=list)   # 正文/转发/评论里的真实外链
    is_long: bool = False

    @property
    def all_text(self) -> str:
        """正文 + 转发理由 + 评论 + 外链，供链接提取使用。"""
        parts = [self.text, self.repost_text, self.comments_text, "\n".join(self.links)]
        return "\n".join(x for x in parts if x)

    @property
    def all_pics(self) -> list[str]:
        out, seen = [], set()
        for u in list(self.pics) + list(self.repost_pics):
            key = u.split("/")[-1].split("?")[0]
            if key and key not in seen:
                seen.add(key)
                out.append(u)
        return out


def decode_sinaurl(url: str) -> str:
    """weibo.cn/sinaurl?u=<enc> 或 ?toasturl=<enc> → 真实地址。"""
    m = SINAURL_RE.match(url)
    if not m:
        return url
    try:
        return unquote(unquote(m.group(1)))
    except Exception:
        return url


def html_body_and_links(raw: str) -> tuple[str, list[str]]:
    """把正文 HTML 拆成（干净文本, 外链列表）。

    外链不留在正文里：短链在 X 上会占 23 字符额度，真正要发的是转存后自己的分享链接。
    """
    links: list[str] = []
    if not raw:
        return "", links

    def repl(m: re.Match) -> str:
        href, inner = m.group(1), m.group(2)
        real = decode_sinaurl(html.unescape(href))
        host = urlparse(real).netloc.lower()
        # 之前只认 t.cn / sinaurl，正文里直接贴的 pan.quark.cn 会被替换成「网页链接」
        # 四个字、真实 URL 丢掉 —— 库里大量 has_netdisk=1 却零链接的帖就是这么来的。
        # 现在网盘域名和短链都提出来，其余外链保持原样留在正文。
        is_netdisk = any(h in host for h in NETDISK_HOSTS)
        is_short = host.endswith(SHORT_HOST) or "sinaurl" in href
        is_out = real.startswith("http") and (is_netdisk or is_short)
        if is_out:
            links.append(real)
            return ""
        text = TAG_RE.sub("", inner).strip()
        return text

    s = A_RE.sub(repl, raw)
    s = s.replace("<br />", "\n").replace("<br/>", "\n").replace("<br>", "\n")
    s = IMG_ALT_RE.sub(lambda m: m.group(1), s)
    s = re.sub(r'<span class="url-icon">.*?</span>', "", s, flags=re.S)
    s = TAG_RE.sub("", s)
    s = html.unescape(s)
    s = SPACE_RE.sub(" ", s)
    body = "\n".join(line.strip() for line in s.splitlines()).strip()
    return body, list(dict.fromkeys(links))


def parse_time(s: str) -> int:
    """created_at → unix 秒。解析不出来返回 0（**不要**回落到当前时间）。

    回落成 now 会让一条三年前的老帖在时间窗判定里冒充「刚刚发布」，
    这正是「队列里冒出 80 分钟前旧帖」的根因之一；未知时间一律当 0，
    由调用方按「不在窗口内」处理。
    """
    for fmt in ("%a %b %d %H:%M:%S %z %Y", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return int(datetime.strptime(s, fmt).timestamp())
        except (ValueError, TypeError):
            continue
    return 0


class WeiboClient:
    BASE = "https://weibo.com"

    def __init__(self, cookie: str = "", uid: str = "", min_interval: float = 1.2,
                 timeout: int = 25, pool=None, max_switch: int = 3):
        """pool: CookiePool 实例。给了池子就走池子调度，单条 cookie 只作兜底。"""
        self.s = requests.Session()
        self.s.headers.update({
            "User-Agent": PC_UA,
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "zh-CN,zh;q=0.9",
            "X-Requested-With": "XMLHttpRequest",
            "Referer": f"https://weibo.com/u/{uid}" if uid else "https://weibo.com/",
        })
        self.pool = pool
        self.max_switch = max_switch
        self._cid = 0
        self._dead: set[int] = set()      # 本轮已经换掉的号，不再重复挑
        if cookie and cookie.strip():
            self.s.headers["Cookie"] = cookie.strip()
        if pool:
            self._use_pool()
        self.min_interval = min_interval
        self.timeout = timeout
        self._last = 0.0

    # ---------- Cookie 调度 ----------
    def _use_pool(self) -> bool:
        """从池里挑一个号装到 session 上。返回是否成功。"""
        try:
            cid, ck = self.pool.pick(exclude=self._dead)
        except Exception:
            return False
        self._cid = cid
        self.s.headers["Cookie"] = ck
        return True

    def rotate(self, reason: str = "") -> bool:
        """当前号作废，换下一个。返回 False 表示池里也没号了。"""
        if not self.pool:
            return False
        if self._cid:
            self.pool.mark_fail(self._cid, reason)
            self._dead.add(self._cid)
        return self._use_pool()

    def _ok(self) -> None:
        if self.pool and self._cid:
            self.pool.mark_ok(self._cid)

    def _throttle(self) -> None:
        gap = time.time() - self._last
        if gap < self.min_interval:
            time.sleep(self.min_interval - gap)
        self._last = time.time()

    def _get(self, path: str, params: dict | None = None, retries: int = 3) -> dict:
        url = path if path.startswith("http") else f"{self.BASE}{path}"
        last_err = ""
        switched = 0
        attempt = 0
        while attempt < retries:
            self._throttle()
            try:
                r = self.s.get(url, params=params, timeout=self.timeout)
            except requests.RequestException as e:
                last_err = f"{type(e).__name__}: {e}"
                attempt += 1
                time.sleep(1.5 * attempt)
                continue
            if r.status_code in (418, 432, 403):
                err = f"HTTP {r.status_code}，Cookie 失效或触发风控"
                # 有池子就换号重来，没池子直接抛
                if self.pool and switched < self.max_switch and self.rotate(err):
                    switched += 1
                    continue
                raise WeiboAuthError(err)
            if r.status_code >= 500:
                last_err = f"HTTP {r.status_code}"
                attempt += 1
                time.sleep(2 * attempt)
                continue
            if "json" not in r.headers.get("content-type", ""):
                err = "接口返回 HTML 而不是 JSON —— Cookie 已失效"
                if self.pool and switched < self.max_switch and self.rotate(err):
                    switched += 1
                    continue
                raise WeiboAuthError(err + "。重新登录 weibo.com 后复制完整 Cookie")
            try:
                data = r.json()
            except ValueError:
                last_err = f"JSON 解析失败: {r.text[:120]}"
                attempt += 1
                continue
            if data.get("ok") == -100:
                err = "ok=-100：Cookie 失效"
                if self.pool and switched < self.max_switch and self.rotate(err):
                    switched += 1
                    continue
                raise WeiboAuthError(err + "，请更新 Cookie")
            self._ok()
            return data
        raise WeiboError(f"请求失败 {url} {params} -> {last_err}")

    # ---------- 用户 ----------
    def profile(self, uid: str) -> dict:
        data = self._get("/ajax/profile/info", {"uid": uid})
        return (data.get("data") or {}).get("user") or {}

    # ---------- 时间线 ----------
    def timeline_page(self, uid: str, page: int = 1, feature: int = 0) -> list[dict]:
        data = self._get("/ajax/statuses/mymblog",
                         {"uid": uid, "page": page, "feature": feature})
        return (data.get("data") or {}).get("list") or []

    def timeline(self, uid: str, max_pages: int = 3, stop_before_ts: int = 0,
                 known_mids: set[str] | None = None, skip_top: bool = True,
                 stats: dict | None = None) -> list[dict]:
        """该用户的微博列表（发布倒序）。

        置顶帖默认剔除：它排在最前面但发布时间可能是几个月前，混进来会被当成
        「最新一条」，也会让时间窗过滤每次都在同一批老帖上空转。
        剔除数量写进 stats["top_skipped"]，供调用方在日志里交代清楚。
        """
        known_mids = known_mids or set()
        if stats is not None:
            stats.setdefault("top_skipped", 0)
        out: list[dict] = []
        for page in range(1, max_pages + 1):
            rows = self.timeline_page(uid, page)
            if not rows:
                break
            fresh = []
            for mb in rows:
                if skip_top and mb.get("isTop"):
                    if stats is not None:
                        stats["top_skipped"] += 1
                    continue
                fresh.append(mb)
            if not fresh:
                continue
            stale = 0
            for mb in fresh:
                mid = str(mb.get("mid") or "")
                ts = parse_time(mb.get("created_at", ""))
                out.append(mb)
                # 时间解析不出来的（ts=0）按「已过期」算：宁可不抓，也不能把
                # 一条时间未知的老帖当成窗口内的新帖放进来。
                if mid in known_mids or (stop_before_ts and (not ts or ts < stop_before_ts)):
                    stale += 1
            if stale >= len(fresh):
                break
        return out

    # ---------- 长文 ----------
    def long_text(self, ident: str) -> str:
        body, _ = self.long_text_with_links(ident)
        return body

    def long_text_with_links(self, ident: str) -> tuple[str, list[str]]:
        if not ident:
            return "", []
        try:
            data = self._get("/ajax/statuses/longtext", {"id": ident}, retries=2)
        except WeiboError:
            return "", []
        return html_body_and_links((data.get("data") or {}).get("longTextContent", ""))

    # ---------- 评论 ----------
    def comments(self, numeric_id: str, uid: str = "", count: int = 20,
                 pages: int = 1) -> tuple[str, list[str]]:
        texts, links = [], []
        max_id = "0"
        for _ in range(max(1, pages)):
            try:
                data = self._get("/ajax/statuses/buildComments", {
                    "is_reload": 1, "id": numeric_id, "is_show_bulletin": 2,
                    "is_mix": 0, "count": count, "max_id": max_id, "uid": uid,
                }, retries=2)
            except WeiboError:
                break
            rows = data.get("data")
            if not isinstance(rows, list) or not rows:
                break
            for row in rows:
                t, ls = html_body_and_links(row.get("text", ""))
                if t:
                    texts.append(t)
                links.extend(ls)
            max_id = str(data.get("max_id") or "0")
            if max_id in ("0", "", "None"):
                break
        return "\n".join(texts), list(dict.fromkeys(links))

    # ---------- 详情 ----------
    def show(self, ident: str) -> dict | None:
        try:
            return self._get("/ajax/statuses/show", {"id": ident}, retries=2)
        except WeiboError:
            return None

    # ---------- 解析 ----------
    def to_post(self, mb: dict, fetch_long: bool = True, fetch_comments: bool = False,
                comment_pages: int = 1) -> Post:
        mblogid = str(mb.get("mblogid") or "")
        numeric = str(mb.get("id") or mb.get("mid") or "")
        uid = str((mb.get("user") or {}).get("id") or "")

        text, links = html_body_and_links(mb.get("text", ""))
        # url_struct 里有服务端解析好的 long_url，比吃短链更准
        for item in (mb.get("url_struct") or []):
            lu = item.get("long_url") or ""
            if lu.startswith("http") and lu not in links:
                links.append(lu)

        if fetch_long and mb.get("isLongText"):
            body, ls = self.long_text_with_links(numeric or mblogid)
            if len(body) > len(text):
                text = body
            for l in ls:
                if l not in links:
                    links.append(l)

        pics: list[str] = []
        infos = mb.get("pic_infos") or {}
        if isinstance(infos, dict):
            for pid in (mb.get("pic_ids") or list(infos)):
                info = infos.get(pid) or {}
                url = ((info.get("largest") or {}).get("url")
                       or (info.get("original") or {}).get("url")
                       or (info.get("large") or {}).get("url"))
                if url:
                    pics.append(url)
        for p in (mb.get("pics") or []):        # 兼容老结构
            u = ((p.get("large") or {}).get("url") or p.get("url"))
            if u:
                pics.append(u)

        videos: list[str] = []
        page_info = mb.get("page_info") or {}
        media_info = page_info.get("media_info") or {}
        if page_info.get("type") == "video" or page_info.get("object_type") == "video":
            for key in ("stream_url_hd", "mp4_720p_mp4", "stream_url"):
                v = media_info.get(key)
                if v and v.startswith("http"):
                    videos.append(v)
                    break
            for u in (page_info.get("urls") or {}).values():
                if isinstance(u, str) and u.startswith("http") and ".mp4" in u:
                    videos.append(u)
        videos = list(dict.fromkeys(videos))

        repost_text, repost_pics = "", []
        rt = mb.get("retweeted_status")
        if rt:
            repost_text, rl = html_body_and_links(rt.get("text", ""))
            for l in rl:
                if l not in links:
                    links.append(l)
            if rt.get("isLongText"):
                body, ls = self.long_text_with_links(
                    str(rt.get("id") or rt.get("mblogid") or ""))
                if len(body) > len(repost_text):
                    repost_text = body
                for l in ls:
                    if l not in links:
                        links.append(l)
            rinfos = rt.get("pic_infos") or {}
            if isinstance(rinfos, dict):
                for pid in (rt.get("pic_ids") or list(rinfos)):
                    info = rinfos.get(pid) or {}
                    u = ((info.get("largest") or {}).get("url")
                         or (info.get("large") or {}).get("url"))
                    if u:
                        repost_pics.append(u)

        comments_text = ""
        if fetch_comments:
            comments_text, comment_links = self.comments(numeric, uid, pages=comment_pages)
            for l in comment_links:
                if l not in links:
                    links.append(l)

        return Post(
            mid=numeric or mblogid,
            uid=uid,
            created_at=parse_time(mb.get("created_at", "")),
            text=text,
            source_url=(f"https://weibo.com/{uid}/{mblogid}" if mblogid
                        else f"https://weibo.com/{uid}"),
            pics=pics,
            videos=videos,
            repost_text=repost_text,
            repost_pics=repost_pics,
            comments_text=comments_text,
            links=links,
            is_long=bool(mb.get("isLongText")),
        )


def query_param(url: str, name: str) -> str:
    return (parse_qs(urlparse(url).query).get(name) or [""])[0]
