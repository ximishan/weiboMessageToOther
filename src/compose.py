# -*- coding: utf-8 -*-
"""X 文案组装。

X 的长度不是按字符数算：CJK 记 2 权重，拉丁字符记 1，每个链接固定记 23。
所以 280 字符上限对中文实际只有 ~140 字。这里按权重截断正文，链接和话题永远保留。
"""
from __future__ import annotations

import re
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .weibo import Post

URL_RE = re.compile(r"https?://\S+")

# 微博正文里不值得带到 X 的噪声
NOISE = [
    re.compile(r"^\s*网页链接\s*$", re.M),
    re.compile(r"展开\s*$"),
    re.compile(r"^\s*收起\s*[dD]?\s*$", re.M),
    re.compile(r"O网页链接"),
]


def _char_weight(ch: str) -> int:
    o = ord(ch)
    if (0x1100 <= o <= 0x115F or 0x2E80 <= o <= 0xA4CF or 0xAC00 <= o <= 0xD7A3
            or 0xF900 <= o <= 0xFAFF or 0xFE30 <= o <= 0xFE4F
            or 0xFF00 <= o <= 0xFF60 or 0xFFE0 <= o <= 0xFFE6
            or 0x1F300 <= o <= 0x1FAFF or 0x20000 <= o <= 0x3FFFD):
        return 2
    return 1


def weighted_len(text: str) -> int:
    """X 的 weighted length。链接统一按 23 计。"""
    total = 0
    last = 0
    for m in URL_RE.finditer(text):
        total += sum(_char_weight(c) for c in text[last:m.start()])
        total += 23
        last = m.end()
    total += sum(_char_weight(c) for c in text[last:])
    return total


def truncate_weighted(text: str, limit: int) -> str:
    if weighted_len(text) <= limit:
        return text
    out, used = [], 0
    for ch in text:
        w = _char_weight(ch)
        if used + w > limit - 1:      # 留 1 给省略号
            break
        out.append(ch)
        used += w
    return "".join(out).rstrip() + "…"


def clean(text: str) -> str:
    s = text or ""
    # 微博正文尾部常挂一堆零宽字符（U+200B/200C/200D/FEFF），不剥掉会把行尾判断搞乱
    for ch in ("\u200b", "\u200c", "\u200d", "\ufeff", "\u2060"):
        s = s.replace(ch, "")
    # 下面几条正则会连着斜杠一起压（"x：/ 链接 / k：链接" 的清理），
    # 但 "https://" 也是连斜杠 —— 先把 URL 摘出来存好，清理完再塞回去，
    # 否则发出去的正文里是 "https:/pan.quark.cn" 这种废链。
    urls: list[str] = []

    def _stash(m):
        urls.append(m.group(0))
        return f"\x00{len(urls) - 1}\x00"

    s = URL_RE.sub(_stash, s)
    for pat in NOISE:
        s = pat.sub("", s)
    # 博主习惯写 "x: 链接 d：链接 k：链接"，链接被剥离后只剩孤立标签，清掉
    s = re.sub(r"(?:^|[/／|])\s*[xdkXＤK]\s*[:：]\s*(?=[/／|]|$)", "", s, flags=re.M)
    s = re.sub(r"\s*[/／|]\s*(?=[/／|])", "", s)
    s = re.sub(r"[ \t]*[/／|][ \t]*$", "", s, flags=re.M)
    s = s.strip(" /／|")
    s = re.sub(r"[ \t]+\n", "\n", s)
    s = re.sub(r"\n{3,}", "\n\n", s)
    s = re.sub(r"\x00(\d+)\x00", lambda m: urls[int(m.group(1))], s)
    return s.strip()


# 网盘显示名。发帖时一条微博里常同时挂夸克/百度/迅雷三条链接，
# 不标名字读者分不清哪条是哪个盘。
PAN_NAME = {
    "quark": "夸克", "baidu": "百度", "xunlei": "迅雷",
    "aliyun": "阿里云盘", "189": "天翼云", "caiyun": "和彩云",
    "weiyun": "微云", "123pan": "123云盘",
}


def build_links(credits: list[dict], hints: dict | None = None) -> str:
    """把多条「我方分享链接」拼成发帖用的清单块。

    credits 每项 {provider, url, code}。提取码直接跟在同一条链接后面：
    百度/迅雷的提取码和链接分两行发出去，读者复制时十次有九次漏。

    hints: {provider: 追加在该行末尾的提示}。夸克分享页在 X App 内置浏览器里会被
    风控拦成「该链接暂时无法访问」（PC 和普通手机浏览器都正常），不加提示读者
    会以为链接是废的。
    """
    hints = hints or {}
    lines = []
    for c in credits:
        url = (c.get("url") or "").strip()
        if not url:
            continue
        provider = (c.get("provider") or "").strip()
        name = PAN_NAME.get(provider, "网盘")
        line = f"📦 {name}：{url}"
        code = (c.get("code") or "").strip()
        if code:
            line += f" 提取码：{code}"
        hint = (hints.get(provider) or "").strip()
        if hint:
            line += f" {hint}"
        lines.append(line)
    return "\n".join(lines)


def build(post: "Post", share_url: str, passcode: str, template: str,
          tags: str = "", max_weight: int = 275,
          credits: list[dict] | None = None,
          pan_hints: dict | None = None) -> tuple[str, bool]:
    """返回 (正文, 是否做了截断)。链接与话题不参与截断预算。

    credits 传了就按多盘清单渲染（模板用 {links}）；不传则退回单条
    {share_url} + {passcode_line}，老模板不改也能跑。
    """
    body = clean(post.text)
    # 优先保留带网盘链接的那一段
    if share_url and share_url in body:
        body = body.replace(share_url, "").strip()

    if credits:
        # 模板里可能没写 {links}：这时把清单顶到正文后面，别把多出来的盘丢掉
        links_block = build_links(credits, pan_hints)
        primary_url = (credits[0].get("url") or "")
        primary_code = (credits[0].get("code") or "")
    else:
        links_block = ""
        primary_url = share_url or ""
        primary_code = passcode or ""

    tag_line = " ".join(
        "#" + re.sub(r"[\s#]", "", t) for t in (tags or "").split(",") if t.strip()
    )
    passcode_line = f"🔑 提取码：{primary_code}\n" if primary_code else ""

    # 先算固定部分的权重，剩余给正文。skeleton 里链接一律给真实值：
    # 链接按 23 计权，给占位符会把预算算歪，正文就会被多砍一截。
    skeleton = template.format(
        text="", share_url=primary_url or "https://pan.quark.cn",
        passcode_line=passcode_line,
        links=links_block or "📦 网盘：https://pan.quark.cn",
        source_url=post.source_url, tags=tag_line,
    )
    budget = max(40, max_weight - weighted_len(skeleton))
    trimmed = truncate_weighted(body, budget)
    text = template.format(
        text=trimmed, share_url=primary_url, passcode_line=passcode_line,
        links=links_block, source_url=post.source_url, tags=tag_line,
    ).strip()
    if credits and "{links}" not in template and links_block:
        text = f"{text}\n{links_block}"
    return text, trimmed != body


def first_line(text: str, limit: int = 40) -> str:
    line = (text or "").strip().splitlines()[0] if (text or "").strip() else ""
    return line[:limit]
