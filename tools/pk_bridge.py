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
import re
import sys
import time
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
    # name 在夸克是存进来的目录名，在百度直接把源链接吐回来 —— 原始返回一并带上，
    # 定位不到时好判断到底存到哪去了
    return {"name": name or "", "account": acc.get("name", ""),
            "msg": msg or "", "raw": name if isinstance(name, (dict, list)) else str(name)}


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


def _list_dir(ad, path: str, limit: int = 500):
    try:
        ok, files, _msg = unwrap(ad.get_files(path, limit=limit))
    except Exception:
        return []
    return list(files or []) if ok else []


def _fid(f) -> str:
    return str(getattr(f, "fsid", "") or "")


def _name_match(name: str, tops: list[str]) -> bool:
    """网盘里的名字是不是分享根层那几个（同名，或带 (1)/(2) 这种重名后缀）。"""
    for n in tops:
        if name == n or name.startswith(n + "("):
            return True
    return False



# ---------------- 同名合并（只更新，不新建目录） ----------------
_NAME_SUFFIX = re.compile(r"[\(（]\s*\d+\s*[\)）]\s*$")


def _base_name(name: str) -> str:
    """去掉网盘自动加的 (1)/(2) 重名后缀。"""
    return _NAME_SUFFIX.sub("", (name or "").strip()).strip()


def _name_eq(a: str, b: str) -> bool:
    """两个名字是不是同一个东西：完全相同，或只差一个 (n) 重名后缀。"""
    a, b = (a or "").strip(), (b or "").strip()
    if not a or not b:
        return False
    return a == b or _base_name(a) == _base_name(b)


def _find_entry(files: list, name: str):
    """在目录列表里找同名的条目。

    优先级：完全同名 > 基名相同且没带 (n) 后缀的那个（原始目录）> 其它带后缀的。
    盘里同时有 `X`、`X(1)`、`X(2)` 时必须落到 `X` 上，
    否则合并会把内容灌进一个早就废弃的副本里。
    """
    name = (name or "").strip()
    if not name:
        return None
    exact = next((f for f in files if f.name == name), None)
    if exact is not None:
        return exact
    base = _base_name(name)
    cands = [f for f in files if _base_name(f.name) == base]
    if not cands:
        return None
    plain = [f for f in cands if f.name == base]
    if plain:
        return plain[0]
    cands.sort(key=lambda f: int(getattr(f, "mtime", 0) or 0), reverse=True)
    return cands[0]


def _share_tree(ad, url: str, pwd: str):
    """读分享结构。返回 (roots, children)。children[fid] = 该目录下的子项列表。

    roots 用 top_only 那次的结果，children 用全量那次；
    有的盘（百度的一部分分享）全量也只给根层 —— 那种情况 children 里没有条目，
    调用方要能退回到「暂存目录 + 移动合并」的路子。
    """
    roots: list[dict] = []
    children: dict[str, list[dict]] = {}
    try:
        ok, items, _m = unwrap(ad.share_inspect(url, pwd, True))
        if ok:
            roots = flat_items(items)
    except Exception:
        roots = []
    try:
        ok, items, _m = unwrap(ad.share_inspect(url, pwd, False))
        if ok:
            for it in flat_items(items):
                children.setdefault(it["pdir_fid"] or "0", []).append(it)
    except Exception:
        children = {}
    if not roots and children:
        roots = children.get("0", [])
    return roots, children


def _merge_share_into(ad, url: str, pwd: str, dest_path: str, share_fid: str,
                      children: dict, stat: dict, depth: int = 0) -> None:
    """把分享里 share_fid 下的内容合并进盘里已存在的 dest_path。

    只补缺的：同名文件跳过，同名目录递归进去，新目录整棵转进来。
    """
    if depth > 8:
        return
    kids = children.get(share_fid) or []
    if not kids:
        return
    have = _list_dir(ad, dest_path)
    missing: list[str] = []
    for it in kids:
        name = it.get("name") or ""
        hit = _find_entry(have, name)
        if it.get("isdir"):
            if hit is not None and getattr(hit, "isdir", False):
                _merge_share_into(ad, url, pwd, f"{dest_path.rstrip('/')}/{hit.name}",
                                  it["fid"], children, stat, depth + 1)
            else:
                missing.append(it["fid"])          # 整棵子目录直接转进来
        else:
            if hit is not None:
                stat["skipped"] += 1               # 已有同名文件，不重复转
            else:
                missing.append(it["fid"])
    if not missing:
        return
    _transfer_fids(ad, url, pwd, dest_path, missing, stat)


def _transfer_fids(ad, url: str, pwd: str, dest_path: str, fids: list, stat: dict) -> bool:
    """转一批 fid 到 dest_path。整批失败就逐个重试，避免一个坏 fid 拖死整批。"""
    try:
        ok, _n, _m = unwrap(ad.transfer_items(url, pwd, dest_path, fids))
        if ok:
            stat["added"] += len(fids)
            return True
    except Exception:
        pass
    good = 0
    for fid in fids:
        try:
            ok, _n, _m = unwrap(ad.transfer_items(url, pwd, dest_path, [fid]))
            if ok:
                good += 1
        except Exception:
            stat["failed"] += 1
    stat["added"] += good
    return good > 0


def _merge_staging(ad, url: str, pwd: str, target: str, root_name: str,
                   dest_path: str, stat: dict) -> bool:
    """读不到分享子层时的兜底：先整棵转进暂存目录，再把缺的搬进原目录。

    比直接覆盖安全：原目录一个文件都不会丢，暂存目录用完就删。
    """
    staging = f"{target.rstrip('/')}/.merge_{int(time.time())}"
    try:
        ad.create_folder(staging)
    except Exception:
        return False
    try:
        ok, _n, _m = unwrap(ad.transfer(url, pwd, staging))
        if not ok:
            return False
    except Exception:
        return False
    for _ in range(6):
        if _list_dir(ad, staging):
            break
        time.sleep(2)

    inner = _list_dir(ad, staging)
    src = staging
    hit = _find_entry(inner, root_name) if inner else None
    if hit is not None and getattr(hit, "isdir", False):
        src = f"{staging}/{hit.name}"
    moved = _move_missing(ad, src, dest_path, stat, 0)

    # 暂存目录连同里面的东西一起删掉，别在目标目录里留垃圾
    try:
        parent = staging.rsplit("/", 1)[0] or "/"
        name = staging.rsplit("/", 1)[-1]
        for f in _list_dir(ad, parent):
            if f.name == name:
                ad.delete([f])
                break
    except Exception:
        pass
    return moved


def _move_missing(ad, src_path: str, dest_path: str, stat: dict, depth: int) -> bool:
    """把 src_path 里 dest_path 缺的条目搬过去；同名目录递归，同名文件跳过。"""
    if depth > 8:
        return False
    src = _list_dir(ad, src_path)
    if not src:
        return False
    have = _list_dir(ad, dest_path)
    todo = []
    for f in src:
        hit = _find_entry(have, f.name)
        if getattr(f, "isdir", False) and hit is not None and getattr(hit, "isdir", False):
            _move_missing(ad, f"{src_path.rstrip('/')}/{f.name}",
                          f"{dest_path.rstrip('/')}/{hit.name}", stat, depth + 1)
            continue
        if hit is not None:
            stat["skipped"] += 1
            continue
        todo.append(f)
    if not todo:
        return True
    try:
        ok, _d, _m = unwrap(ad.move(todo, dest_path))
        if ok:
            stat["added"] += len(todo)
            return True
    except Exception:
        pass
    return False


def _reuse_share(ad, picks: list) -> dict:
    """盘里这个目录之前分享过就沿用原链接 —— 目录内容更新，旧链接自动跟着更新。"""
    try:
        ok, rows, _m = unwrap(ad.share_list())
    except Exception:
        return {}
    if not ok or not rows:
        return {}
    names = {p.name for p in picks}
    bases = {_base_name(p.name) for p in picks}
    hit = None
    for r in rows:
        if not isinstance(r, dict):
            continue
        nm = str(r.get("res_name") or r.get("name") or "").strip()
        if not nm:
            continue
        if nm in names or _base_name(nm) in bases:
            if hit is None or int(r.get("time") or 0) > int(hit.get("time") or 0):
                hit = r
    if not hit:
        return {}
    link = hit.get("link") or hit.get("share_url") or hit.get("url") or ""
    if not link:
        return {}
    return {"share_url": link, "passcode": hit.get("pwd") or hit.get("passcode") or "",
            "share_id": str(hit.get("shareid") or hit.get("share_id") or "")}


def op_transfer_share(req):
    """转存 + 立刻分享，一条龙。pipeline 主流程用这个。

    merge=True（默认）时走「同名合并」：目标目录里已经有同名目录，就**不新建目录**，
    只把分享里缺的文件补进去，原目录继续用（之前发出去的分享链接也跟着自动更新）。
    只有目标目录里没有同名条目时才整棵转存。

    认领「刚存进来的东西」不能只信 transfer() 的返回值：
      * 夸克返回的是目录名，还会自动加「(1)」后缀，并且保留源文件 mtime；
      * 百度返回的是**源链接本身**，名字一点用没有；
      * 百度在目标目录已有同名目录时**静默不落盘**，接口照样返回成功。
    所以统一改成：转存前先给目标目录拍快照，转存后轮询等新 fid 出现；
    再用分享根层的名字过滤（分享里可能有好几个根条目，要一起分享）。
    """
    pan = req.get("pan", "quark")
    ad, acc = make(pan, req.get("acc_id", ""))
    target = (req.get("target_dir") or "/").rstrip("/") or "/"
    url = req.get("url", "")
    pwd = req.get("pwd", "") or ""
    merge = bool(req.get("merge", True))
    reuse = bool(req.get("reuse_share", True))
    period = int(req.get("period") or 0)
    title = req.get("title", "") or ""

    roots, children = _share_tree(ad, url, pwd)
    tops = [r["name"] for r in roots if r.get("name")]

    stat = {"added": 0, "skipped": 0, "failed": 0}
    notes: list[str] = []
    picks: list = []

    if merge and roots:
        files = _list_dir(ad, target)
        todo_fids: list[str] = []
        for r in roots:
            nm = r.get("name") or ""
            if not nm:
                continue
            hit = _find_entry(files, nm)
            if hit is not None and getattr(hit, "isdir", False):
                # 已有同名目录 → 只补差异，目录本身不动
                dest = f"{target.rstrip('/')}/{hit.name}"
                picks.append(hit)
                if children.get(r["fid"]):
                    _merge_share_into(ad, url, pwd, dest, r["fid"], children, stat)
                    notes.append(f"《{hit.name}》合并进原目录")
                else:
                    # 读不到分享子层：整棵转进暂存目录，再把缺的搬进原目录
                    if _merge_staging(ad, url, pwd, target, nm, dest, stat):
                        notes.append(f"《{hit.name}》经暂存目录合并进原目录")
                    else:
                        notes.append(f"《{hit.name}》合并失败，保持原目录不变")
            elif hit is not None:
                # 同名但是个文件：不敢覆盖，整棵转进来让网盘自己加后缀
                todo_fids.append(r["fid"])
                notes.append(f"{nm} 与已有文件同名，按新条目转存")
            else:
                todo_fids.append(r["fid"])
        if todo_fids:
            _transfer_fids(ad, url, pwd, target, todo_fids, stat)
    else:
        # 关掉合并：整棵转存。靠「转存前快照 + 转存后等新 fid」认领新条目，
        # 不能信 transfer() 的返回值（夸克给目录名、百度给源链接）
        before = {_fid(f) for f in _list_dir(ad, target)}
        ok, name, msg = unwrap(ad.transfer(url, pwd, target))
        if not ok:
            raise RuntimeError(msg or "转存失败")
        for _ in range(5):
            cur = _list_dir(ad, target)
            fresh = [f for f in cur if _fid(f) and _fid(f) not in before]
            if fresh:
                picks = fresh
                break
            time.sleep(2)

    # 落盘可能延迟（百度尤其明显），轮询几次再下结论
    files: list = []
    for _ in range(5):
        files = _list_dir(ad, target)
        if any(_name_match(f.name, tops) for f in files) if tops else files:
            break
        time.sleep(2)

    if tops:
        named = [f for f in files if _name_match(f.name, tops)]
        if named:
            # 多个同名副本时只留「原始目录」，别把 (1)(2) 一起分享出去
            picks = []
            for t in tops:
                hit = _find_entry(named, t)
                if hit is not None and hit not in picks:
                    picks.append(hit)
    if not picks and tops:
        picks = [f for f in files if _name_match(f.name, tops)][:20]

    if not picks:
        return {"name": "", "save_path": "", "share_url": "", "passcode": "",
                "account": acc.get("name", ""), "merged": False, "stat": stat,
                "msg": "转存接口返回成功，但目标目录里没出现新文件"
                       "（同名被拦 / 账号被限流 / 分享已失效），分享需手动创建"}

    picks.sort(key=lambda f: int(getattr(f, "mtime", 0) or 0), reverse=True)
    picks = picks[:20]

    old = _reuse_share(ad, picks) if reuse else {}
    if old.get("share_url"):
        return {"name": picks[0].name, "save_path": picks[0].path,
                "share_url": old["share_url"], "passcode": old["passcode"],
                "msg": "沿用原分享链接（目录内容已更新）；" + "；".join(notes),
                "account": acc.get("name", ""), "merged": bool(notes),
                "stat": stat, "items": [f.name for f in picks]}

    res = ad.share(picks, "", period, title or picks[0].name)
    sok, sdata, smsg = unwrap(res)
    if not sok:
        return {"name": picks[0].name, "save_path": picks[0].path, "share_url": "",
                "passcode": "", "account": acc.get("name", ""), "merged": bool(notes),
                "stat": stat, "msg": f"已转存，创建分享失败：{smsg}"}
    rows = sdata if isinstance(sdata, list) else [sdata]
    r = rows[0] if rows and isinstance(rows[0], dict) else {}
    return {
        "name": picks[0].name,
        "save_path": picks[0].path,
        "share_url": r.get("link") or r.get("share_url") or "",
        "passcode": r.get("pwd") or r.get("passcode") or "",
        "msg": ("；".join(notes) + "；" if notes else "") + (smsg or "成功"),
        "account": acc.get("name", ""),
        "merged": bool(notes),
        "stat": stat,
        "items": [f.name for f in picks],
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


def op_introspect(req):
    """列出适配器有哪些方法（联调用）。"""
    ad, _ = make(req.get("pan", "quark"), req.get("acc_id", ""))
    out = {}
    for n in dir(ad):
        if n.startswith("_"):
            continue
        f = getattr(ad, n)
        if callable(f):
            try:
                import inspect as _i
                out[n] = str(_i.signature(f))
            except (TypeError, ValueError):
                out[n] = "()"
    return {"methods": out, "attrs": [n for n in dir(ad) if not n.startswith("_") and not callable(getattr(ad, n))]}


def op_search(req):
    """按关键词搜网盘（转存后定位用）。"""
    ad, _ = make(req.get("pan", "quark"), req.get("acc_id", ""))
    ok, files, msg = unwrap(ad.search(req.get("keyword", ""), req.get("path", "") or ""))
    if not ok:
        raise RuntimeError(msg or "搜索失败")
    return {"files": [flat_file(f) for f in (files or [])]}


def op_move(req):
    """把网盘里的文件/目录挪到目标目录。"""
    ad, _ = make(req.get("pan", "quark"), req.get("acc_id", ""))
    dest = (req.get("dest_dir") or "/").rstrip("/") or "/"
    out = []
    for path in (req.get("paths") or []):
        path = (path or "").rstrip("/")
        if not path:
            continue
        parent = path.rsplit("/", 1)[0] or "/"
        name = path.rsplit("/", 1)[-1]
        ok, files, msg = unwrap(ad.get_files(parent, limit=500))
        if not ok:
            raise RuntimeError(msg or "列目录失败")
        hit = next((f for f in (files or []) if f.name == name), None)
        if hit is None:
            raise RuntimeError(f"{parent} 下没有 {name}")
        mok, _d, mmsg = unwrap(ad.move([hit], dest))
        if not mok:
            raise RuntimeError(mmsg or "移动失败")
        out.append(f"{dest}/{name}".replace("//", "/"))
    return {"moved": out}


def op_oauth_status(req):
    """百度/迅雷的 oauth 状态：token 还在不在、能不能续。"""
    ad, acc = make(req.get("pan", "quark"), req.get("acc_id", ""))
    out = {"account": acc.get("name", ""), "acc_id": acc.get("id", ""),
           "oauth": {k: (v if isinstance(v, (str, int, float, bool)) else str(v))
                     for k, v in (acc.get("oauth") or {}).items()}}
    for fn in ("oauth_valid", "oauth_ready"):
        f = getattr(ad, fn, None)
        if f is None:
            continue
        try:
            out[fn] = f()
        except Exception as e:
            out[fn] = f"ERR {e}"
    return out


def op_oauth_start(req):
    """重新走设备码登录：返回验证链接/二维码内容，用户扫码或点链接后 poll。"""
    ad, acc = make(req.get("pan", "quark"), req.get("acc_id", ""))
    f = getattr(ad, "oauth_request_device", None)
    if f is None:
        raise RuntimeError("这个网盘不支持设备码登录")
    res = f()
    ok, data, msg = unwrap(res)
    if not ok:
        raise RuntimeError(msg or "申请设备码失败")
    return {"device": data if isinstance(data, dict) else {"raw": str(data)},
            "account": acc.get("name", "")}


def op_oauth_poll(req):
    """设备码登录轮询：用户确认后拿 token 并写回账号。"""
    ad, acc = make(req.get("pan", "quark"), req.get("acc_id", ""))
    f = getattr(ad, "oauth_poll_token", None)
    if f is None:
        raise RuntimeError("这个网盘不支持设备码登录")
    res = f(req.get("device_code", ""))
    ok, data, msg = unwrap(res)
    return {"ok": bool(ok), "data": data if isinstance(data, (dict, list)) else str(data),
            "msg": msg or "", "account": acc.get("name", "")}


def op_token_refresh(req):
    """迅雷 sso 过期时先试自动续期（不用扫码）。"""
    ad, acc = make(req.get("pan", "quark"), req.get("acc_id", ""))
    out = {"account": acc.get("name", "")}
    for fn in ("oauth_try_refresh", "oauth_refresh_token"):
        f = getattr(ad, fn, None)
        if f is None:
            continue
        try:
            r = f()
            ok, data, msg = unwrap(r) if isinstance(r, tuple) else (bool(r), r, "")
            out[fn] = {"ok": bool(ok), "data": data if isinstance(data, (dict, list)) else str(data),
                       "msg": msg or ""}
        except Exception as e:
            out[fn] = {"ok": False, "msg": f"{type(e).__name__}: {e}"}
    try:
        ok, msg = ad.check_login()
        out["login"] = bool(ok)
        out["login_msg"] = msg
    except Exception as e:
        out["login"] = False
        out["login_msg"] = str(e)
    return out


def op_module_api(req):
    """列出网盘管家模块顶层有哪些函数（找登录入口用）。"""
    mod = load_module()
    import inspect as _i
    out = {}
    for n in dir(mod):
        if n.startswith("_"):
            continue
        f = getattr(mod, n)
        if callable(f):
            try:
                out[n] = str(_i.signature(f))
            except (TypeError, ValueError):
                out[n] = "()"
    return {"api": out}


def op_open_login(req):
    """拉起网盘管家的登录窗口（迅雷 sso 过期时用）。需要人工扫码/确认。"""
    mod = load_module()
    pan = req.get("pan", "xunlei")
    acc_id = req.get("acc_id", "")
    tried = []
    for fn, args in (("relogin_account", (pan, acc_id)),
                     ("run_webview_login_child", (pan,)),
                     ("run_webview_qr_child", (pan,))):
        f = getattr(mod, fn, None)
        if f is None:
            continue
        try:
            r = f(*args)
            tried.append({"fn": fn, "ret": str(r)[:200]})
            break
        except TypeError:
            try:
                r = f(pan)
                tried.append({"fn": fn, "ret": str(r)[:200]})
                break
            except Exception as e:
                tried.append({"fn": fn, "err": f"{type(e).__name__}: {e}"})
        except Exception as e:
            tried.append({"fn": fn, "err": f"{type(e).__name__}: {e}"})
    return {"pan": pan, "tried": tried}


OPS = {
    "ping": op_ping,
    "introspect": op_introspect,
    "module_api": op_module_api,
    "open_login": op_open_login,
    "search": op_search,
    "oauth_status": op_oauth_status,
    "token_refresh": op_token_refresh,
    "oauth_start": op_oauth_start,
    "oauth_poll": op_oauth_poll,
    "move": op_move,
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
