# -*- coding: utf-8 -*-
"""漫剧身份判定：两条内容是不是同一部剧。

规则（按用户口径）
------------------
看正文里书名号《》中的内容，一致就是同一部漫剧：
    《漫剧AA》12      →  漫剧aa
    《漫剧AA》1-13    →  漫剧aa   （集数、期数、火苗 emoji 都不算）
    《漫剧AA》花絮    →  漫剧aa

没有书名号的条目（少数博主直接写「听雪 1-8 🍚」「千年爱恋 26-27 🐰（超级好看）」）
走兜底：取首行，去掉链接、括号里的碎碎念、集数期数、emoji 和「更/完结/花絮/TV/版」
这类尾巴，只留剧名本体 —— 否则同一个剧换个集数就会被当成新资源再转一遍。

归一化只做去噪，不做模糊匹配：「漫剧AA」和「漫剧AAA」是两部剧，猜错就是漏发或重发。
"""
from __future__ import annotations

import re

BOOK_RE = re.compile(r"《([^《》\n]{1,60})》")
# 书名号内只清空白与装饰符
_STRIP = re.compile(r"[\s\u3000·•・,，。.、!！?？~～\-—_✦★☆🔥🐰🍚🐳]+")
_EMOJI = re.compile(
    "[\U0001F300-\U0001FAFF\U00002600-\U000027BF\U0001F1E6-\U0001F1FF]+")

# 兜底路径用的去噪：括号里的备注、链接、集数、常见尾巴
_URL_RE = re.compile(r"https?://\S+")
_BRACKET_RE = re.compile(r"[（(【\[][^）)】\]]{0,40}[）)】\]]")
_DIGITS_RE = re.compile(r"\d+")
_TAIL_WORDS = re.compile(
    r"(更至最新|更新至|更|完结|未完结|花絮|特别篇|番外|全集|全|第一季|第二季|第三季"
    r"|第四季|第五季|第六季|季|集|话|期|tv|TV|韩|日|版|if线|if|线|新|旧)")


def normalize(name: str) -> str:
    """剧名归一化。"""
    s = (name or "").strip()
    s = _EMOJI.sub("", s)
    s = _STRIP.sub("", s)
    return s.lower()


def _fallback_key(text: str) -> str:
    """没有书名号时的兜底键：首行去噪后剩下的剧名本体。"""
    first = (text or "").strip().splitlines()[0] if (text or "").strip() else ""
    first = _URL_RE.sub("", first)
    first = _BRACKET_RE.sub("", first)          # 「（超级好看！！）」「（韩）」这类备注
    first = _EMOJI.sub("", first)
    first = _DIGITS_RE.sub("", first)           # 集数 1-8 / 26-27 / 更10 全去掉
    first = _TAIL_WORDS.sub("", first)
    return normalize(first)


def drama_key(text: str, fallback: bool = True) -> str:
    """从一条内容里取出「漫剧身份」键。取不到返回空串。

    fallback=False 时只认书名号（严格口径），没有书名号就返回空串 = 不判重。
    """
    if not text:
        return ""
    m = BOOK_RE.search(text)
    key = normalize(m.group(1)) if m else (_fallback_key(text) if fallback else "")
    # 只剩标点的键（「🍚：3🥣」这种）没有身份意义，判重只会误伤，直接放弃
    if len(re.findall(r"[\u4e00-\u9fa5a-z0-9]", key)) < 2:
        return ""
    return key
