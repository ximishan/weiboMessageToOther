# -*- coding: utf-8 -*-
"""从「文阵·网盘管家」exe 里抽出 pankeeper_tool.pyc。

为什么要抽：网盘管家的三大盘适配器（夸克 / 百度 / 迅雷）全在
pankeeper_tool.pyc 里，PyInstaller 把它压进了 exe 尾部的 PYZ 归档。
直接跑 exe 只能点界面；抽出来就能当库用，转存 / 增量同步 / 分享
全部可以由我们自己的流水线驱动。

账号不用重新登录：网盘管家把 cookie 存在
    D:\\文阵数据\\文阵网盘管家\\accounts.json
（混淆过的，模块内 _deobfuscate 还原），桥接层直接读同一份。

用法：
    python tools/pk_extract.py                # 抽到 vendor/pankeeper/
    python tools/pk_extract.py --exe <路径>   # 指定 exe
    python tools/pk_extract.py --force        # 忽略缓存重新抽

抽取结果带 .meta.json（exe 大小 + mtime），exe 升级后会自动重抽，
不用手动管版本对不上。
"""
from __future__ import annotations

import argparse
import json
import struct
import sys
import zlib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT_DIR = ROOT / "vendor" / "pankeeper"

DEFAULT_EXES = [
    Path(r"D:\文阵软件\网盘管家\app\2.0.1\文阵_网盘管家.exe"),
    Path(r"D:\文阵软件\网盘管家\文阵_网盘管家.exe"),
]

# PYZ 里要抽的模块。pankeeper_tool 是适配器本体；
# 另三个是它可能懒加载的同族模块，一起备着。
WANTED = ("pankeeper_tool", "pankeeper_auth", "pankeeper_lic_token", "pankeeper_update")

COOKIE = b"MEI\x0c\x0b\x0a\x0b\x0e"


def find_exe(explicit: str = "") -> Path:
    if explicit:
        p = Path(explicit)
        if not p.exists():
            raise SystemExit(f"指定的 exe 不存在: {p}")
        return p
    for p in DEFAULT_EXES:
        if p.exists():
            return p
    # 版本目录会随更新变化，兜底扫一遍
    base = Path(r"D:\文阵软件\网盘管家\app")
    if base.exists():
        cands = sorted(base.glob("*/文阵_网盘管家.exe"),
                       key=lambda x: x.stat().st_mtime, reverse=True)
        if cands:
            return cands[0]
    raise SystemExit("找不到 文阵_网盘管家.exe，用 --exe 指定路径")


def read_archive(exe: Path) -> tuple[dict, bytes]:
    """返回 (TOC 字典, 归档起始位置之后的整块数据)。"""
    d = exe.read_bytes()
    i = d.rfind(COOKIE)
    if i < 0:
        raise SystemExit(f"{exe} 不是 PyInstaller 打包的程序（找不到 MEI 标记）")
    pkglen, tocpos, toclen, _pyvers = struct.unpack(">IIII", d[i + 8:i + 24])
    start = len(d) - pkglen
    toc = d[start + tocpos:start + tocpos + toclen]
    entries: dict = {}
    p = 0
    while p < len(toc):
        elen = struct.unpack(">i", toc[p:p + 4])[0]
        entry = toc[p + 4:p + elen]
        p += elen
        pos, clen, ulen, cflag, typcd = struct.unpack(">iiiBB", entry[:14])
        name = entry[14:].split(b"\x00")[0].decode("utf-8", "replace")
        entries[name] = (pos, clen, ulen, cflag, chr(typcd))
    return entries, d[start:]


def extract(exe: Path, force: bool = False) -> dict:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    st = exe.stat()
    meta_path = OUT_DIR / ".meta.json"
    meta = {}
    if meta_path.exists() and not force:
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except Exception:
            meta = {}
    sig = {"exe": str(exe), "size": st.st_size, "mtime": int(st.st_mtime)}
    if meta.get("sig") == sig and (OUT_DIR / "pankeeper_tool.pyc").exists():
        return {"ok": True, "cached": True, "dir": str(OUT_DIR), **meta.get("info", {})}

    entries, blob = read_archive(exe)
    if "PYZ.pyz" not in entries:
        raise SystemExit("归档里没有 PYZ.pyz，无法定位模块")
    pos, clen, _ulen, cflag, _t = entries["PYZ.pyz"]
    pyz = blob[pos:pos + clen]
    if cflag:
        pyz = zlib.decompress(pyz)
    if pyz[:4] != b"PYZ\x00":
        raise SystemExit("PYZ 头不对，可能不是 Python 3 的包")

    # PYZ 布局：magic(4) + python magic(4) + TOC 偏移(4) + 数据
    import marshal
    tocpos = struct.unpack(">I", pyz[8:12])[0]
    toc = dict(marshal.loads(pyz[tocpos:]))

    out = {}
    for name in WANTED:
        if name not in toc:
            continue
        _typ, mpos, mlen = toc[name]
        raw = pyz[mpos:mpos + mlen]
        # toc 里的 typ 是 is_pkg，不是压缩标记；PYZ 条目一律 zlib
        try:
            raw = zlib.decompress(raw)
        except zlib.error:
            pass
        (OUT_DIR / f"{name}.pyc").write_bytes(raw)
        out[name] = len(raw)

    if "pankeeper_tool" not in out:
        raise SystemExit("PYZ 里没有 pankeeper_tool，版本结构可能变了")

    info = {"modules": out, "py_magic": pyz[4:8].hex()}
    meta_path.write_text(json.dumps({"sig": sig, "info": info}, ensure_ascii=False, indent=1),
                         encoding="utf-8")
    return {"ok": True, "cached": False, "dir": str(OUT_DIR), **info}


def main() -> int:
    ap = argparse.ArgumentParser(description="抽取网盘管家适配器模块")
    ap.add_argument("--exe", default="", help="文阵_网盘管家.exe 路径")
    ap.add_argument("--force", action="store_true", help="忽略缓存重新抽")
    a = ap.parse_args()
    exe = find_exe(a.exe)
    r = extract(exe, a.force)
    print(json.dumps(r, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
