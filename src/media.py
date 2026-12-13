# -*- coding: utf-8 -*-
"""图片下载（尺寸段归一 + 压到 X 限制）。

微博图片域名下路径第二段是尺寸标识：
    /thumb150/ /mw690/ /orj360/ /bmiddle/ /small/ /large/ /original/ ...

实测（uid 7982893314，同一张 pid 逐段拉下来放大右下角比对）：
    large / original / mw2000  → 1080x810，94902B，右下角「微博 logo + @昵称」清晰可见
    orj1080                    → 同样带
    woriginal                  → 同样带，只是压缩更狠（47592B，画质更差）
    bmiddle                    → 440x330，带
**结论：博主开了水印的话，所有尺寸段都是服务端烧好的，换段拿不到干净图。**
只有博主本人后台导出的原图才没水印。所以去水印只能从像素上做（见 watermark.py，
默认关闭，media.remove_watermark=false 时不调用）。

尺寸段归一的用处是拿**最大尺寸**：接口偶尔给 thumb/orj 小图，
统一抬到 large（部分图 large 不存在时才回落 original）。
`!` 之后的裁剪参数（`!/fw/600`）必须切掉，否则仍走裁剪渲染；`?` 参数同理。
"""
from __future__ import annotations

import io
import logging
import os
import re
from pathlib import Path

import requests

log = logging.getLogger("pipeline")

SIZE_SEG = re.compile(
    r"^(?P<host>https?://[^/]+)/(?P<seg>thumb\d+|thumbnail|mw\d+|orj\d+|sti\d+|bmiddle|small|square|wap\d+|largest|large|original|crop\.[\d.]+)/(?P<rest>.+)$",
    re.I,
)

IMG_HOSTS = ("sinaimg.cn", "weibocdn.com")


def normalize(url: str) -> str:
    """切掉裁剪参数与查询串，统一 https。"""
    u = url.strip()
    u = u.split("!")[0].split("?")[0]
    if u.startswith("http://"):
        u = "https://" + u[len("http://"):]
    return u


def unwatermark(url: str, prefer: str = "large") -> str:
    """把尺寸段替换成原图段。非微博图床的原样返回。"""
    base = normalize(url)
    m = SIZE_SEG.match(base)
    if not m:
        return base
    host = m.group("host")
    if not any(h in host for h in IMG_HOSTS):
        return base
    return f"{host}/{prefer}/{m.group('rest')}"


def candidates(url: str, extra: tuple[str, ...] = ("original",)) -> list[str]:
    """下载候选：先去水印，再原图段，最后原 URL 兜底。"""
    out = [unwatermark(url, "large")]
    for seg in extra:
        out.append(unwatermark(url, seg))
    out.append(normalize(url))
    seen, uniq = set(), []
    for u in out:
        if u not in seen:
            seen.add(u)
            uniq.append(u)
    return uniq


def _is_image(content: bytes) -> bool:
    if len(content) < 12:
        return False
    return (content[:3] == b"\xff\xd8\xff" or content[:8] == b"\x89PNG\r\n\x1a\n"
            or content[:6] in (b"GIF87a", b"GIF89a") or content[:4] == b"RIFF")


class MediaDownloader:
    def __init__(self, cfg: dict):
        m = cfg["media"]
        self.dir = Path(m["dir"])
        self.dir.mkdir(parents=True, exist_ok=True)
        self.max_bytes = int(m.get("max_bytes", 5 * 1024 * 1024))
        self.timeout = int(m.get("timeout", 30))
        self.max_images = int(m.get("max_images", 4))
        self.do_remove_wm = bool(m.get("remove_watermark", True))
        self.s = requests.Session()
        self.s.headers.update({
            "User-Agent": m.get("user_agent", "Mozilla/5.0"),
            "Referer": "https://weibo.com/",   # sinaimg 校验 referer，m.weibo.cn 会被 403
            "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
        })

    def download_one(self, url: str, dest_stem: Path) -> tuple[Path | None, str]:
        last = ""
        for cand in candidates(url):
            try:
                r = self.s.get(cand, timeout=self.timeout)
            except requests.RequestException as e:
                last = f"{type(e).__name__}: {e}"
                continue
            if r.status_code != 200 or not _is_image(r.content):
                last = f"{r.status_code} {r.headers.get('content-type', '')} {len(r.content)}B"
                continue
            ext = ".png" if r.content[:8] == b"\x89PNG\r\n\x1a\n" else \
                  ".gif" if r.content[:3] == b"GIF" else ".jpg"
            out = dest_stem.with_suffix(ext)
            out.write_bytes(r.content)
            return out, f"ok {len(r.content)}B <- {cand}"
        return None, f"failed: {last}"

    def prepare_for_x(self, path: Path) -> Path:
        """X 单图上限 5MB、长边 4096。超限则等比压到 2560px / q88。"""
        if path.stat().st_size <= self.max_bytes:
            return path
        try:
            from PIL import Image
        except ImportError:
            return path
        img = Image.open(path)
        img = img.convert("RGB")
        img.thumbnail((2560, 2560), Image.LANCZOS)
        out = path.with_name(path.stem + "_x.jpg")
        img.save(out, "JPEG", quality=88, optimize=True, progressive=True)
        if out.stat().st_size <= self.max_bytes:
            return out
        img.thumbnail((1600, 1600), Image.LANCZOS)
        img.save(out, "JPEG", quality=80, optimize=True)
        return out

    def grab(self, mid: str, urls: list[str]) -> list[Path]:
        """下载一条微博的前 N 张图，返回可直接发给 X 的本地路径。

        下载产物（raw）永远保留原样，去水印结果另存 `*_wm.*`。这样改了水印算法或
        开关后重跑能重新处理，不会被上一轮的成品污染。
        """
        if not urls:
            return []
        folder = self.dir / mid
        folder.mkdir(parents=True, exist_ok=True)
        out: list[Path] = []
        for i, u in enumerate(urls[: self.max_images], 1):
            name = normalize(u).rsplit("/", 1)[-1]
            stem = folder / f"{i:02d}_{Path(name).stem}"
            raw = self._existing_raw(stem)
            if raw is None:
                raw, msg = self.download_one(u, stem)
                if not raw:
                    log.warning("图片下载失败 mid=%s 第 %d 张：%s", mid, i, msg)
                    continue
            out.append(self._finalize(raw))
        return out

    @staticmethod
    def _existing_raw(stem: Path) -> Path | None:
        """已经下载过的原图（任何扩展名）。旧版只认 .jpg，png/gif 每次都重下。"""
        for ext in (".jpg", ".jpeg", ".png", ".gif", ".webp"):
            p = stem.with_suffix(ext)
            if p.exists() and p.stat().st_size > 1024:
                return p
        return None

    def _finalize(self, raw: Path) -> Path:
        """raw → 去水印 → 压到 X 限制。产物另存，raw 不动。

        旧版命中缓存时直接返回原图，去水印和 prepare_for_x 都被跳过 —— 队列里
        用过的图全是带水印的原始文件，就是这么来的。
        """
        if not self.do_remove_wm or raw.suffix.lower() not in (".jpg", ".jpeg", ".png"):
            return self.prepare_for_x(raw)

        out = raw.with_name(raw.stem + "_wm" + raw.suffix)
        fresh = (out.exists() and out.stat().st_size > 1024
                 and out.stat().st_mtime >= raw.stat().st_mtime)
        if not fresh:
            try:
                from PIL import Image
                from .watermark import remove as wm_remove   # 懒加载：关了就不碰 numpy
                cleaned, had = wm_remove(Image.open(raw))
                if had:
                    cleaned.save(out, quality=95, subsampling=0)
                else:
                    out.write_bytes(raw.read_bytes())   # 没水印也落一份，当缓存标记
            except Exception as e:
                log.warning("去水印失败，回退原图 %s：%s", raw.name, e)
                return self.prepare_for_x(raw)
        return self.prepare_for_x(out)


def cleanup_empty(root: Path) -> None:
    """删掉抓取失败留下的空目录。"""
    if not root.exists():
        return
    for d in sorted(root.iterdir(), reverse=True):
        if d.is_dir() and not any(d.iterdir()):
            os.rmdir(d)
