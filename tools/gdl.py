# -*- coding: utf-8 -*-
"""gallery-dl 封装：用开源工具抓微博图片。

为什么留着它而不是全用 src/media.py：
  - gif / livephoto 它有原生分支（pic.type == gif 时走 pic["video"]，动图能直接拿 mp4）
  - 它的 archive 文件按 status_id 去重，补历史比我们自己写游标省事
  - 微博改前端时它跟进得比我们快

它做不到的：
  - 抓到的图带水印（服务端烧的，所有尺寸段都带），它不也没打算处理
  - 拿不到单条微博的正文/评论/网盘链接 —— 那些仍走 src/weibo.py

用法：
    python tools/gdl.py --uid 7982893314 --range 1-20
    python tools/gdl.py --uid 7982893314 --dest data/gdl
    python tools/gdl.py --status https://weibo.com/7982893314/OxAbCdEfG
    python tools/gdl.py --uid 7982893314 --urls-only      # 只打印 URL，不下载
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def dump_cookies(raw: str, path: Path) -> int:
    """config 里的 Cookie 请求头串 → Netscape cookies.txt。"""
    lines = ["# Netscape HTTP Cookie File"]
    n = 0
    for seg in raw.split(";"):
        seg = seg.strip()
        if not seg or "=" not in seg:
            continue
        k, v = seg.split("=", 1)
        k, v = k.strip(), v.strip()
        if not k:
            continue
        # 微博的 SUB / SUBP 是 .weibo.com 域，其余按同域下发也能过校验
        lines.append(f".weibo.com\tTRUE\t/\tFALSE\t0\t{k}\t{v}")
        n += 1
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return n


def data_root(cfg: dict) -> Path:
    """和 src/cfg.py 同一套规则：cookies.txt / 下载目录都落数据根，不写项目盘。"""
    p = Path((cfg.get("runtime") or {}).get("data_root") or ROOT)
    return p if p.is_absolute() else (ROOT / p)


def build(uid: str, dest: Path, rng: str, urls_only: bool, cookies: Path) -> list[str]:
    args = [
        sys.executable, "-m", "gallery_dl",
        "--cookies", str(cookies),
        "-D", str(dest),
        # 文件名用 序号_原始文件名，和 src/media.py 的落盘命名保持一致
        "-o", "directory=[]",
        "-f", "{num:>02}_{filename}.{extension}",
    ]
    if rng:
        args += ["--range", rng]
    if urls_only:
        args.append("-g")
    args.append(f"https://weibo.com/u/{uid}")
    return args


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--uid", help="微博 UID；不给就读 config.json")
    ap.add_argument("--status", help="单条微博 URL，优先级高于 uid")
    ap.add_argument("--dest", default="data/gdl")
    ap.add_argument("--range", default="", help="如 1-20 / 5-")
    ap.add_argument("--urls-only", action="store_true")
    ap.add_argument("--config", default=str(ROOT / "config.json"))
    a = ap.parse_args()

    cfg = json.loads(Path(a.config).read_text(encoding="utf-8"))
    w = cfg["weibo"]
    uid = a.uid or w.get("uid", "")
    if not (uid or a.status):
        print("缺 uid：--uid 或 config.json 的 weibo.uid", file=sys.stderr)
        return 2
    if not w.get("cookie"):
        print("缺 cookie：config.json 的 weibo.cookie 为空", file=sys.stderr)
        return 2

    root = data_root(cfg)
    root.mkdir(parents=True, exist_ok=True)
    cookies = root / "cookies.txt"
    n = dump_cookies(w["cookie"], cookies)
    dest = Path(a.dest)
    if not dest.is_absolute():
        # data/gdl 这类相对路径同时相对项目根和数据根都认：
        # 先看数据根下有没有，有就用数据根，否则按项目根算
        under_data = root / dest
        dest = under_data if under_data.exists() or not (ROOT / dest).exists() else (ROOT / dest)
    dest.mkdir(parents=True, exist_ok=True)

    args = build(uid, dest, a.range, a.urls_only, cookies)
    if a.status:
        args[-1] = a.status
    print(f"[gdl] cookies={n} 写 cookies.txt", file=sys.stderr)
    print("[gdl] " + " ".join(args[1:]), file=sys.stderr)
    return subprocess.call(args)


if __name__ == "__main__":
    raise SystemExit(main())
