# -*- coding: utf-8 -*-
"""汇总帖展开：把「一条微博 + 一个在线文档」拆成 N 个独立资源条目。

为什么需要它
------------
博主常发「1213汇总」这种帖：正文只有一个短链，落地页是在线文档（超级文档 sdocapp.com），
文档里按段落列出几十条资源，每条带 d / k / x 三个网盘短链。普通单资源帖的处理方式
（正文提链接 → 转存 → 发一条 X）对它完全失效：正文里一个网盘域名都没有，
旧逻辑会直接标 skipped，一条资源都发不出去。

文档结构（实测 2026-12-13 的 1213汇总）
--------------------------------------
SSR 出来的 HTML 里正文就是普通 <p> 段落：

    <p>《假少爷真威风》47</p>
    <p>d：<a href="https://pan.baidu.com/s/1xxx?pwd=6x25">…</a></p>
    <p>k：<a href="http://t.cn/AXHRqMWi">…</a></p>
    <p>x：<a href="http://t.cn/AXTNMGcl">…</a></p>

规则：没有链接的段落是标题，带链接的段落归属当前标题；遇到下一个标题就切条目。
链接本身可能是 t.cn 短链，交给 linkx.extract_links 统一展开 + 认网盘 + 找提取码。

注意：文档里的资源是「补漏」用的，博主明确说「今天外面的帖子会非常不全」——
所以这些条目里有一部分单帖已经发过了，调用方必须按源链接去重，别重复发。
"""
from __future__ import annotations

import html
import logging
import re

import requests

log = logging.getLogger("sdoc")

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36")

# 目前只见到超级文档（微博文档）。加新域名时把它的分享页形态也确认一遍。
DOC_HOSTS = ("sdocapp.com",)

P_RE = re.compile(r"<p\b[^>]*>(.*?)</p>", re.S | re.I)
A_RE = re.compile(r'<a\b[^>]*href="([^"]+)"[^>]*>(.*?)</a>', re.S | re.I)
TAG_RE = re.compile(r"<[^>]+>")
URL_RE = re.compile(r"https?://[^\s\"'<>，。、；：）】]+")


def is_doc_url(url: str) -> bool:
    """是不是在线文档的分享页。"""
    if not url:
        return False
    u = url.lower()
    return any(h in u for h in DOC_HOSTS)


def find_doc_urls(text: str) -> list[str]:
    """从正文里挑出文档链接（去重保序）。"""
    out: list[str] = []
    for m in URL_RE.finditer(text or ""):
        u = m.group(0).rstrip("，。,.)）]】\"'")
        if is_doc_url(u) and u not in out:
            out.append(u)
    return out


def fetch(url: str, timeout: int = 25) -> str:
    """拉文档分享页 HTML。匿名可读，不需要 Cookie。"""
    r = requests.get(url, timeout=timeout, headers={"User-Agent": UA})
    r.raise_for_status()
    if not r.encoding or r.encoding.lower() in ("iso-8859-1", "ascii"):
        r.encoding = "utf-8"
    return r.text


def _para(raw: str) -> tuple[str, list[str]]:
    """一个 <p> → (去掉链接后的文字, 链接列表)。"""
    links = [html.unescape(h).strip() for h, _ in A_RE.findall(raw)]
    body = A_RE.sub("", raw)
    body = html.unescape(TAG_RE.sub("", body)).replace("\xa0", " ").strip()
    # 行内没做 <a> 的裸链也收进来
    for m in URL_RE.finditer(body):
        u = m.group(0).rstrip("，。,.)）]】")
        if u not in links:
            links.append(u)
    return body, links


def parse_entries(page: str) -> list[dict]:
    """文档 HTML → [{title, links}]，按文档顺序。"""
    entries: list[dict] = []
    cur = {"title": "", "links": []}
    for raw in P_RE.findall(page or ""):
        text, links = _para(raw)
        if links:
            cur["links"].extend(links)
            # 标题和链接挤在同一段时，文字部分当标题
            if text and not cur["title"]:
                cur["title"] = text
            continue
        if not text:
            continue
        if cur["links"]:
            entries.append(cur)
            cur = {"title": text, "links": []}
        else:
            cur["title"] = text
    if cur["links"]:
        entries.append(cur)
    return [e for e in entries if e["links"]]


def entries_from_url(url: str, timeout: int = 25) -> list[dict]:
    """拉文档并解析。失败返回空列表，调用方按「没展开出条目」处理。"""
    try:
        page = fetch(url, timeout=timeout)
    except requests.RequestException as e:
        log.warning("汇总文档拉取失败 %s: %s", url, e)
        return []
    try:
        entries = parse_entries(page)
    except Exception as e:                       # 解析炸了也不能拖垮整轮
        log.warning("汇总文档解析失败 %s: %s: %s", url, type(e).__name__, e)
        return []
    log.info("汇总文档 %s 展开 %d 个条目", url, len(entries))
    return entries
