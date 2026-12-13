# -*- coding: utf-8 -*-
"""网盘分享链接提取。

微博正文里的分享链接有三种形态：
  1. 明链：pan.quark.cn/s/xxx / pan.baidu.com/s/1xxx
  2. 短链：t.cn/A6xxx，需要跟随重定向拿到落地页
  3. 微博外链：m.weibo.cn/sinaurl?u=<urlencoded>，参数里就是真实地址

提取码散落在链接前后，按窗口就近匹配，也吃 URL 自带的 ?pwd=。
"""
from __future__ import annotations

import html
import re
import time
from dataclasses import dataclass
from urllib.parse import unquote, urlparse, parse_qs

import requests

# provider -> 链接正则（host 精确到子域，避免误伤普通网页）
# 尾部可选 query 保留下来：百度/迅雷的 ?pwd=xxxx 就是提取码
_TAIL = r"(?:\?[^\s，。、；：）】\"'<>]*)?"
PROVIDER_PATTERNS: dict[str, re.Pattern] = {
    "quark":   re.compile(r"https?://pan\.quark\.cn/s/[0-9a-zA-Z]+" + _TAIL),
    "uc":      re.compile(r"https?://drive\.uc\.cn/s/[0-9a-zA-Z]+" + _TAIL),
    "baidu":   re.compile(r"https?://pan\.baidu\.com/s/[0-9a-zA-Z_\-]+" + _TAIL),
    "aliyun":  re.compile(r"https?://(?:www\.)?(?:aliyundrive|alipan)\.com/s/[0-9a-zA-Z]+" + _TAIL),
    "115":     re.compile(r"https?://(?:115|115cdn)\.com/s/[0-9a-zA-Z]+" + _TAIL),
    "189":     re.compile(r"https?://cloud\.189\.cn/(?:t|web/share)/[0-9a-zA-Z]+" + _TAIL),
    "xunlei":  re.compile(r"https?://pan\.xunlei\.com/s/[0-9a-zA-Z_\-]+" + _TAIL),
    "123pan":  re.compile(r"https?://(?:www\.)?(?:123pan|123684|123865)\.com/s/[0-9a-zA-Z\-]+" + _TAIL),
    "caiyun":  re.compile(r"https?://caiyun\.139\.com/(?:[a-zA-Z0-9]+/)?[wa]/[0-9a-zA-Z]+" + _TAIL),
    "weiyun":  re.compile(r"https?://share\.weiyun\.com/[0-9a-zA-Z]+" + _TAIL),
}

WETRANSFER = re.compile(r"https?://(?:pan\.)?(?:wetransfer|w\.sinaimg)\.\S+", re.I)
SHORT = re.compile(r"https?://(?:t\.cn|url\.cn)/[0-9a-zA-Z]+")
WEIBO_OUT = re.compile(r"https?://(?:m\.)?weibo\.cn/sinaurl\?(?:.*?)(?:u|toasturl)=([^&\s]+)")

CODE_KW = re.compile(
    r"(?:提取码|提取碼|访问码|訪問碼|访问密码|密码|密碼|口令|pwd|passcode|code)\s*[:：=]?\s*([0-9a-zA-Z]{4,8})",
    re.I,
)
URL_PWD = re.compile(r"[?&](?:pwd|password)=([0-9a-zA-Z]{4,8})", re.I)


@dataclass
class Link:
    provider: str
    url: str
    passcode: str = ""

    def key(self) -> str:
        return f"{self.provider}:{self.url}"

    def __str__(self) -> str:
        return f"{self.provider} {self.url}" + (f" code={self.passcode}" if self.passcode else "")


def _extract_code(haystack: str, start: int, end: int,
                  lo: int | None = None, hi: int | None = None) -> str:
    """在链接附近的窗口里找提取码；先看 URL 本体，再看前后文。

    lo / hi 是相邻链接的边界：一条微博常把三个盘并排贴（d:/k:/x:），
    不夹住的话夸克会捡到迅雷链接里的 ?pwd=，把别人的提取码安在自己头上。
    """
    url = haystack[start:end]
    m = URL_PWD.search(url)
    if m:
        return m.group(1)
    left = max(0, start - 60) if lo is None else max(lo, start - 60)
    right = min(len(haystack), end + 80) if hi is None else min(hi, end + 80)
    window = haystack[left:right]
    m = CODE_KW.search(window)
    if not m:
        return ""
    code = m.group(1)
    # 过滤掉把下一个链接的片段误当提取码的情况
    if code.lower() in ("http", "https", "html", "pan"):
        return ""
    return code


def expand_short(url: str, timeout: int = 10) -> str:
    """t.cn / url.cn 只回一个 302，Location 就是落地页；微博 sinaurl 直接解参数。"""
    m = WEIBO_OUT.search(url)
    if m:
        return unquote(m.group(1))
    if not SHORT.match(url):
        return url
    try:
        r = requests.get(url, timeout=timeout, allow_redirects=False,
                         headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                                                "AppleWebKit/537.36 Chrome/124.0 Safari/537.36"})
    except requests.RequestException:
        return url
    loc = r.headers.get("Location")
    if loc and loc.startswith("http"):
        return loc
    # 少数短链返回 200 + 跳转页。实测有两种形态，都要认：
    #   ① JS：var url = "https://..."   /  window.location = "https://..."
    #   ② 老式 302 页面：<A HREF="https://...">here</A>（汇总帖正文里那条就是这种，
    #      不认的话整条汇总帖会被判成「没有网盘链接」直接跳过）
    body = r.text or ""
    for pat in (r"(?:url|URL)\s*=\s*['\"](https?://[^'\"]+)",
                r"(?:location|Location)\s*(?:=|\.href\s*=)\s*['\"](https?://[^'\"]+)",
                r"<a\b[^>]*href=[\"'](https?://[^\"']+)",
                r"<meta\b[^>]*url=[\"'](https?://[^\"']+)"):
        m = re.search(pat, body)
        if m:
            return html.unescape(m.group(1))
    return url


def extract_links(text: str, expand: bool = True, throttle: float = 0.8) -> list[Link]:
    """从任意文本里提取网盘链接 + 提取码，去重保序。"""
    if not text:
        return []
    found: list[Link] = []
    seen: set[str] = set()

    # 先把微博外链/短链展开，替换回文本，让后面的正则统一处理
    work = text
    if expand:
        for short in set(SHORT.findall(text)):
            real = expand_short(short)
            if real and real != short:
                work = work.replace(short, real)
            time.sleep(throttle)
        for enc in set(WEIBO_OUT.findall(text)):
            real = unquote(enc)
            work = work.replace(f"https://m.weibo.cn/sinaurl?u={enc}", real)

    # 先收集所有命中并排好位置，再逐个取提取码 —— 提取码窗口要用「相邻链接」
    # 夹住，否则一条微博并排贴 d:/k:/x: 三个盘时，夸克会捡到迅雷的 ?pwd=。
    spans: list[tuple[int, int, str, str]] = []
    for provider, pat in PROVIDER_PATTERNS.items():
        for m in pat.finditer(work):
            spans.append((m.start(), m.end(), provider,
                          m.group(0).rstrip("，。,.)）]】")))
    spans.sort(key=lambda s: s[0])

    for i, (start, end, provider, url) in enumerate(spans):
        if url in seen:
            continue
        seen.add(url)
        lo = spans[i - 1][1] if i > 0 else None
        hi = spans[i + 1][0] if i + 1 < len(spans) else None
        code = _extract_code(work, start, end, lo, hi)
        found.append(Link(provider=provider, url=url, passcode=code))

    # 出现 linked 但没识别出 provider 的，记录成 unknown，交给人工
    if not found:
        for m in re.finditer(r"https?://[^\s\u4e00-\u9fa5]{8,}", work):
            host = urlparse(m.group(0)).netloc.lower()
            if any(h in host for h in ("pan.", "drive.", "cloud.", "share.")):
                url = m.group(0).rstrip("，。,.)）]】")
                if url not in seen:
                    seen.add(url)
                    found.append(Link("unknown", url, _extract_code(work, m.start(), m.end())))
    return found


def host_of(url: str) -> str:
    return urlparse(url).netloc.lower()


def query_param(url: str, name: str) -> str:
    return (parse_qs(urlparse(url).query).get(name) or [""])[0]
