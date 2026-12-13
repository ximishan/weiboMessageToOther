# -*- coding: utf-8 -*-
"""网盘管家适配器桥接进程（必须用 Python 3.12 跑）。

pankeeper_tool.pyc 是 3.12 字节码，pipeline 自己是 3.13，跨版本 marshal
加载不了，所以起一个 3.12 子进程常驻，stdin/stdout 走「一行一个 JSON」。
常驻而不是每次起进程：模块 import 要 200ms、每次还要重新塞 cookie，
一轮抓十几条链接时省下的时间很可观。

协议：
    请求  {"id": 1, "op": "transfer", "pan": "quark", "url": "...", ...}
    响应  {"id": 1, "ok": true, "data": {...}}
    响应  {"id": 1, "ok": false, "msg": "..."}

op 列表见 OPS。返回值统一把 tuple / PanFile 摊平成 JSON，
调用方（src/pk.py）不关心网盘管家的内部形状。

注意：网盘管家的授权校验在 WebApi 层（_lic_acc_blocked / _lic_account_limit），
适配器层 make_adapter() 不校验 —— 桥接走的是适配器层。
"""
from __future__ import annotations

import json
import marshal
import sys
import traceback
import types
from pathlib import Path

HERE = Path(__file__).resolve().parent
VENDOR = HERE.parent / "vendor" / "pankeeper"

_mod = None


def load_module():
    """把 pankeeper_tool.pyc 装载成可调用模块。"""
    global _mod
    if _mod is not None:
        return _mod
    pyc = VENDOR / "pankeeper_tool.pyc"
    if not pyc.exists():
        raise RuntimeError(f"没找到 {pyc}，先跑 python tools/pk_extract.py")
    code = marshal.loads(pyc.read_bytes())
    mod = types.ModuleType("pankeeper_tool")
    mod.__file__ = str(pyc)
    sys.modules["pankeeper_tool"] = mod
    exec(code, mod.__dict__)
    _mod = mod
    return mod


# ---------------- 形状摊平 ----------------
def flat_file(f) -> dict:
    """PanFile → dict。extra 里的 pdir_fid / md5 一并带上。"""
    return {
        "name": getattr(f, "name", ""),
        "path": getattr(f, "path", ""),
        "size": int(getattr(f, "size", 0) or 0),
        "isdir": bool(getattr(f, "isdir", False)),
        "mtime": int(getattr(f, "mtime", 0) or 0),
        "fid": str(getattr(f, "fsid", "") or ""),
        "extra": getattr(f, "extra", None) or {},
    }


def flat_items(items) -> list[dict]:
    """share_inspect / transfer_items 返回的裸 dict 列表，字段名不统一。

    夸克给 fid + token，百度给 fsid，迅雷给 id —— 统一成 fid，
    原始字段留在 raw 里，调试时还能查。
    """
    out = []
    for it in items or []:
        if not isinstance(it, dict):
            continue
        fid = (it.get("fid") or it.get("fsid") or it.get("id")
               or it.get("file_id") or "")
        out.append({
            "name": it.get("name") or it.get("file_name") or it.get("filename") or "",
            "fid": str(fid),
            "size": int(it.get("size") or 0),
            "isdir": bool(int(it.get("isdir") or 0)) if str(it.get("isdir", "")).isdigit()
                     else bool(it.get("isdir")),
            "pdir_fid": str(it.get("pdir_fid") or ""),
            "token": it.get("token") or "",
            "raw": it,
        })
    return out


def unwrap(res):
    """适配器普遍返回 (ok, data, msg)。少数返回 (ok, msg) 或 (ok, data)。"""
    if not isinstance(res, tuple):
        return bool(res), res, ""
    if len(res) == 3:
        return bool(res[0]), res[1], (res[2] or "")
    if len(res) == 2:
        return bool(res[0]), res[1], ""
    return bool(res[0]), list(res[1:]), ""


# ---------------- 适配器 ----------------
def make(pan: str, acc_id: str = ""):
    mod = load_module()
    accs = mod.get_accounts(pan) or []
    if not accs:
        raise RuntimeError(f"{pan} 没有已登录账号（去网盘管家界面登录一次）")
    acc = None
    if acc_id:
        acc = next((a for a in accs if a.get("id") == acc_id), None)
        if acc is None:
            raise RuntimeError(f"{pan} 没有账号 {acc_id}")
    else:
        acc = mod.get_active_account(pan) or accs[0]
    ad = mod.make_adapter(pan)
    if ad is None:
        raise RuntimeError(f"不支持的网盘: {pan}")
    ad.set_cookie_str(acc.get("cookie") or "")
    # 百度 / 迅雷光有 cookie 不够，还要 oauth（access_token / sso_token）
    if hasattr(ad, "set_oauth"):
        try:
            ad.set_oauth(acc.get("oauth") or {}, acc.get("id") or "")
        except Exception:
            pass
    return ad, acc


# ---------------- op 实现 ----------------
def op_accounts(req):
    mod = load_module()
    out = {}
    for pan in ("quark", "baidu", "xunlei"):
        try:
            accs = mod.get_accounts(pan) or []
            active = mod.get_active_account(pan)
            out[pan] = {
                "active": (active or {}).get("id", ""),
                "accounts": [{
                    "id": a.get("id", ""),
                    "name": a.get("name", ""),
                    "platform_user_id": a.get("platform_user_id", ""),
                    "time": a.get("time", ""),
                    "has_cookie": bool(a.get("cookie")),
                    "has_oauth": bool(a.get("oauth")),
                } for a in accs],
            }
        except Exception as e:
            out[pan] = {"active": "", "accounts": [], "error": str(e)}
    return out


def op_check(req):
    ad, acc = make(req.get("pan", "quark"), req.get("acc_id", ""))
    ok, msg = ad.check_login()
    data = {"login": bool(ok), "msg": msg, "account": acc.get("name", ""),
            "acc_id": acc.get("id", "")}
    if ok:
        try:
            qok, q, qmsg = unwrap(ad.get_quota())
            if qok and isinstance(q, dict):
                data["quota"] = q
            elif qmsg:
                data["quota_msg"] = qmsg
        except Exception as e:
            data["quota_msg"] = str(e)
    return data


def op_list(req):
    ad, _ = make(req.get("pan", "quark"), req.get("acc_id", ""))
    ok, files, msg = unwrap(ad.get_files(req.get("path", "/"),
                                         limit=req.get("limit")))
    if not ok:
        raise RuntimeError(msg or "列目录失败")
    return {"files": [flat_file(f) for f in (files or [])]}


def op_mkdir(req):
    ad, _ = make(req.get("pan", "quark"), req.get("acc_id", ""))
    ok, data, msg = unwrap(ad.create_folder(req.get("path", "")))
    if not ok:
        raise RuntimeError(msg or "建目录失败")
    return {"path": data}


def op_inspect(req):
    """看分享链接里有什么。top_only=True 只列根层。"""
    ad, _ = make(req.get("pan", "quark"), req.get("acc_id", ""))
    ok, items, msg = unwrap(ad.share_inspect(req.get("url", ""),
                                             req.get("pwd", "") or "",
                                             bool(req.get("top_only"))))
    if not ok:
        raise RuntimeError(msg or "读取分享失败")
    return {"items": flat_items(items)}


def op_transfer(req):
    ad, acc = make(req.get("pan", "quark"), req.get("acc_id", ""))
    ok, name, msg = unwrap(ad.transfer(req.get("url", ""),
                                       req.get("pwd", "") or "",
                                       req.get("target_dir", "/")))
    if not ok:
        raise RuntimeError(msg or "转存失败")
    return {"name": name or "", "account": acc.get("name", "")}


def op_transfer_items(req):
    """只转指定 fids —— 增量补转走这条，不会把整个分享重转一遍。"""
    ad, acc = make(req.get("pan", "quark"), req.get("acc_id", ""))
    fids = [str(x) for x in (req.get("fids") or []) if str(x)]
    if not fids:
        raise RuntimeError("fids 为空")
    ok, name, msg = unwrap(ad.transfer_items(req.get("url", ""),
                                             req.get("pwd", "") or "",
                                             req.get("target_dir", "/"), fids))
    if not ok:
        raise RuntimeError(msg or "增量转存失败")
    return {"name": name or "", "account": acc.get("name", "")}


def op_share(req):
    """把网盘里的一个路径分享出去。path 是网盘内绝对路径。"""
    ad, _ = make(req.get("pan", "quark"), req.get("acc_id", ""))
    path = (req.get("path") or "").rstrip("/")
    if not path:
        raise RuntimeError("path 不能为空")
    parent = path.rsplit("/", 1)[0] or "/"
    name = path.rsplit("/", 1)[-1]
    ok, files, msg = unwrap(ad.get_files(parent, limit=500))
    if not ok:
        raise RuntimeError(msg or "列目录失败")
    hit = next((f for f in (files or []) if f.name == name), None)
    if hit is None:
        raise RuntimeError(f"{parent} 下没有 {name}")
    res = ad.share([hit], req.get("pwd", "") or "",
                   int(req.get("period") or 0), req.get("title", "") or name)
    ok, data, msg = unwrap(res)
    if not ok:
        raise RuntimeError(msg or "创建分享失败")
    rows = data if isinstance(data, list) else [data]
    out = []
    for r in rows:
        if not isinstance(r, dict):
            continue
        out.append({"name": r.get("name", ""),
                    "share_url": r.get("link") or r.get("share_url") or "",
                    "passcode": r.get("pwd") or r.get("passcode") or "",
                    "share_id": r.get("shareid") or r.get("share_id") or ""})
    if not out:
        raise RuntimeError("分享创建了但没拿到链接")
    return {"shares": out}


def op_transfer_share(req):
    """转存 + 立刻分享，一条龙。pipeline 主流程用这个。

    转存后必须回网盘里把刚存进来的目录找出来才能分享。夸克遇到同名会
    自动加「(1)」后缀，而且**保留源文件的 mtime** —— 实测两份同名目录
    mtime 一模一样，按「mtime 最新」挑会挑回旧的那份。所以先记下转存前
    目标目录里已有的 fid，转存后只认没见过的那个。
    """
    pan = req.get("pan", "quark")
    ad, acc = make(pan, req.get("acc_id", ""))
    target = (req.get("target_dir") or "/").rstrip("/") or "/"
    url = req.get("url", "")
    pwd = req.get("pwd", "") or ""

    before: set = set()
    try:
        bok, bfiles, _bmsg = unwrap(ad.get_files(target, limit=500))
        if bok:
            before = {str(getattr(f, "fsid", "") or "") for f in (bfiles or [])}
    except Exception:
        before = set()

    ok, name, msg = unwrap(ad.transfer(url, pwd, target))
    if not ok:
        raise RuntimeError(msg or "转存失败")

    lok, files, lmsg = unwrap(ad.get_files(target, limit=500))
    if not lok:
        return {"name": name, "save_path": f"{target}/{name}".replace("//", "/"),
                "share_url": "", "passcode": "",
                "msg": f"已转存，但列目录失败（{lmsg}），分享需手动创建"}
    base = (name or "").strip()
    named = [f for f in (files or [])
             if f.name == base or f.name.startswith(base + "(")]
    fresh = [f for f in named if str(getattr(f, "fsid", "") or "") not in before]
    hit = (fresh[0] if fresh else
           (max(named, key=lambda f: int(getattr(f, "mtime", 0) or 0)) if named else None))
    if hit is None:
        return {"name": name, "save_path": f"{target}/{name}".replace("//", "/"),
                "share_url": "", "passcode": "",
                "msg": "已转存，但没在目标目录找到它，分享需手动创建"}

    res = ad.share([hit], "", int(req.get("period") or 0),
                   req.get("title", "") or hit.name)
    sok, sdata, smsg = unwrap(res)
    if not sok:
        return {"name": hit.name, "save_path": hit.path, "share_url": "",
                "passcode": "", "msg": f"已转存，创建分享失败：{smsg}"}
    rows = sdata if isinstance(sdata, list) else [sdata]
    r = rows[0] if rows and isinstance(rows[0], dict) else {}
    return {
        "name": hit.name,
        "save_path": hit.path,
        "share_url": r.get("link") or r.get("share_url") or "",
        "passcode": r.get("pwd") or r.get("passcode") or "",
        "msg": smsg or "成功",
        "account": acc.get("name", ""),
    }


def op_ping(req):
    mod = load_module()
    return {"version": getattr(mod, "VERSION", ""),
            "data_dir": str(getattr(mod, "DATA_DIR", ""))}


def op_delete(req):
    """删网盘里的一个路径（联调清理、手动整理都用得上）。"""
    ad, _ = make(req.get("pan", "quark"), req.get("acc_id", ""))
    path = (req.get("path") or "").rstrip("/")
    if not path or path == "/":
        raise RuntimeError("path 不能为空或根目录")
    parent = path.rsplit("/", 1)[0] or "/"
    name = path.rsplit("/", 1)[-1]
    ok, files, msg = unwrap(ad.get_files(parent, limit=500))
    if not ok:
        raise RuntimeError(msg or "列目录失败")
    hit = next((f for f in (files or []) if f.name == name), None)
    if hit is None:
        raise RuntimeError(f"{parent} 下没有 {name}")
    dok, _d, dmsg = unwrap(ad.delete([hit]))
    if not dok:
        raise RuntimeError(dmsg or "删除失败")
    return {"path": path}


def op_share_list(req):
    """列我方已创建的分享（用来按链接反查 share_id，再决定要不要撤销）。"""
    ad, _ = make(req.get("pan", "quark"), req.get("acc_id", ""))
    ok, rows, msg = unwrap(ad.share_list())
    if not ok:
        raise RuntimeError(msg or "拉分享列表失败")
    out = []
    for r in rows or []:
        if not isinstance(r, dict):
            continue
        out.append({
            "share_id": str(r.get("share_id") or r.get("shareid") or r.get("id") or ""),
            "share_url": r.get("share_url") or r.get("link") or r.get("url") or "",
            "title": r.get("title") or r.get("name") or "",
            "passcode": r.get("passcode") or r.get("pwd") or "",
            "raw": r,
        })
    return {"shares": out}


def op_cancel_share(req):
    ad, _ = make(req.get("pan", "quark"), req.get("acc_id", ""))
    ids = [str(x) for x in (req.get("share_ids") or []) if str(x)]
    if not ids:
        raise RuntimeError("share_ids 为空")
    ok, _d, msg = unwrap(ad.cancel_share(ids))
    if not ok:
        raise RuntimeError(msg or "撤销分享失败")
    return {"cancelled": ids}


OPS = {
    "ping": op_ping,
    "accounts": op_accounts,
    "check": op_check,
    "list": op_list,
    "mkdir": op_mkdir,
    "inspect": op_inspect,
    "transfer": op_transfer,
    "transfer_items": op_transfer_items,
    "share": op_share,
    "transfer_share": op_transfer_share,
    "delete": op_delete,
    "share_list": op_share_list,
    "cancel_share": op_cancel_share,
}


def main() -> int:
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        rid = None
        try:
            req = json.loads(line)
            rid = req.get("id")
            fn = OPS.get(req.get("op"))
            if fn is None:
                print(json.dumps({"id": rid, "ok": False,
                                  "msg": f"未知 op: {req.get('op')}"},
                                 ensure_ascii=False), flush=True)
                continue
            data = fn(req)
            print(json.dumps({"id": rid, "ok": True, "data": data},
                             ensure_ascii=False, default=str), flush=True)
        except Exception as e:
            print(json.dumps({
                "id": rid, "ok": False,
                "msg": f"{type(e).__name__}: {e}",
                "trace": traceback.format_exc(limit=3),
            }, ensure_ascii=False), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
