# -*- coding: utf-8 -*-
"""启用油猴里的「Weibo→X 自动发帖」脚本。

背景：脚本曾在油猴里被禁用（enabled:false），导致队列里的任务一直 pending、
没人发帖。症状是 /api/xq/stats 的 beat_age 一直增长（脚本没心跳）。

本工具扫描油猴 Local Extension Settings 下的 .log（LevelDB 追加日志），
把该脚本最后一条 enabled:false 改成 enabled:true 并重算 CRC。
.log 记录格式：crc(4) + len(2) + type(1) + data[len]；crc 覆盖 [type|data]。
false(5字节) -> "true "(5字节，补一个空格) 保持长度，JSON 仍合法。

用法：先关闭 Chrome，再运行本脚本，重开 Chrome 即生效。
运行前自动备份被修改的文件。
"""
import struct, zlib, shutil, glob, os, sys

SETTINGS = (r"C:\Users\Administrator\AppData\Local\Google\Chrome\User Data"
            r"\Default\Local Extension Settings\dhdgffkkebhmkfjojejmpbldmpobfkfo")
UUID = b"627b80e5-0a5e-45aa-8fcc-0aa9d97026de"
BLOCK = 32768


def patch_log(path: str) -> bool:
    data = bytearray(open(path, "rb").read())
    recs, off = [], 0
    while off + 7 <= len(data):
        blk_off = off % BLOCK
        if blk_off > BLOCK - 8:
            off += BLOCK - blk_off
            continue
        crc = struct.unpack_from("<I", data, off)[0]
        ln = struct.unpack_from("<H", data, off + 4)[0]
        typ = data[off + 6]
        if ln > 60000 or off + 7 + ln > len(data):
            break
        recs.append((off, crc, typ, bytes(data[off + 7: off + 7 + ln])))
        off += 7 + ln

    hits = [(o, c, t, d) for (o, c, t, d) in recs
            if UUID in d and b'"enabled":false' in d]
    if not hits:
        return False

    o, crc, typ, d = hits[-1]
    nd = d.replace(b'"enabled":false', b'"enabled":true ', 1)
    assert len(nd) == len(d)
    ncrc = zlib.crc32(bytes([typ]) + nd) & 0xFFFFFFFF
    struct.pack_into("<I", data, o, ncrc)
    data[o + 7: o + 7 + len(nd)] = nd

    shutil.copy2(path, path + ".bak_xenable")
    open(path, "wb").write(data)
    print(f"已启用脚本：{os.path.basename(path)} 记录@{o} CRC {crc:#x} -> {ncrc:#x}")
    print(f"备份：{path}.bak_xenable")
    return True


def main():
    logs = sorted(glob.glob(os.path.join(SETTINGS, "*.log")))
    if not logs:
        print(f"没找到油猴数据目录或 .log 文件：{SETTINGS}")
        print("脚本可能已被 Chrome compact 到 .ldb（此时通常已生效，无需处理）")
        return 1
    done = False
    for p in logs:
        if p.endswith(".bak_xenable"):
            continue
        try:
            done |= patch_log(p)
        except Exception as e:
            print(f"处理 {p} 失败：{e}")
    if not done:
        print("没有需要处理的禁用记录（脚本可能已启用，或状态已 compact 到 .ldb）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
