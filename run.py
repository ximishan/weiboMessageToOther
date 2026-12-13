#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""入口。

    python run.py fetch          只抓最新几条，打印解析结果（验证 Cookie / UID）
    python run.py once           跑一轮完整流程
    python run.py watch          常驻轮询
    python run.py dry            跑一轮但不转存、不发帖
    python run.py test-x         发一条测试推（带一张图可选）
    python run.py test-quark URL 只做转存 + 生成分享链接
    python run.py test-netdisk URL  转存一条分享链接（只做夸克）
    python run.py netdisk-status 看夸克配置与授权状态
    python run.py pool [list|add|test|revive]  管理微博 Cookie 池
    python run.py uid  [list|add|del] 管理监控的微博账号（多账号）
    python run.py web            起本地管理页 http://127.0.0.1:8791
    python run.py stats          看库里状态
    python run.py selftest       离线自测（不联网）
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent

# 后台模式用 pythonw.exe 起（无控制台），此时 sys.stdout / sys.stderr 都是 None，
# 任何一次 print 都会 AttributeError: 'NoneType' object has no attribute 'write'。
# 这里把它们接到数据根下的 stderr.log —— 接 devnull 会让 pythonw 下的崩溃完全无痕。
_HEADLESS = (sys.stdout is None) or (sys.stderr is None)
if _HEADLESS:
    _sink_path = ROOT / "stderr.log"
    try:
        _c = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
        _r = (_c.get("runtime") or {}).get("data_root")
        _sink_path = Path(_r) / "data" / "stderr.log" if _r else _sink_path
    except Exception:
        pass
    try:
        _sink_path.parent.mkdir(parents=True, exist_ok=True)
        _sink = open(_sink_path, "a", encoding="utf-8", errors="replace", buffering=1)
    except Exception:
        _sink = open(os.devnull, "w", encoding="utf-8", errors="replace")
    sys.stdout = sys.stdout or _sink
    sys.stderr = sys.stderr or _sink

sys.path.insert(0, str(ROOT))

from src import cfg as C                      # noqa: E402
from src import compose, linkx, media, netdisk  # noqa: E402
from src.cookiepool import CookiePool         # noqa: E402
from src.pipeline import Pipeline             # noqa: E402
from src.quark import Quark                   # noqa: E402
from src.weibo import WeiboClient             # noqa: E402
from src.xpost import XPoster, make_poster     # noqa: E402


def setup_log(cfg: dict, verbose: bool = True) -> None:
    handlers = [logging.FileHandler(cfg["runtime"]["log"], encoding="utf-8")]
    # pythonw 下 stdout 被接到 stderr.log，再加 StreamHandler 会让每条日志写两遍
    if verbose and not _HEADLESS:
        handlers.append(logging.StreamHandler(sys.stdout))
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)s | %(message)s",
        datefmt="%H:%M:%S",
        handlers=handlers,
        force=True,
    )


def cmd_fetch(cfg: dict, args) -> int:
    """抓取预览：遍历所有配置账号，各打一页。"""
    w = cfg["weibo"]
    uids = C.weibo_uids(cfg)
    if not uids:
        print("! config.weibo.uids 为空。填微博数字 UID（主页地址 weibo.com/u/1234567890 里的那串）")
        return 2
    wb = WeiboClient(w.get("cookie", ""), uids[0], float(w.get("min_interval", 1.2)))
    for uid in uids:
        wb.s.headers["Referer"] = f"https://weibo.com/u/{uid}"
        print("=" * 70)
        try:
            prof = wb.profile(uid)
            print(f"[{uid}] {prof.get('screen_name', '?')}  粉丝 "
                  f"{prof.get('followers_count', '?')}  微博 {prof.get('statuses_count', '?')}")
            raw = wb.timeline(uid, max_pages=args.pages)
            print(f"拉到 {len(raw)} 条")
            for mb in raw[:args.limit]:
                p = wb.to_post(mb, fetch_long=True, fetch_comments=False)
                links = linkx.extract_links(p.all_text, expand=False)
                print("-" * 70)
                print(f"mid={p.mid}  {time.strftime('%Y-%m-%d %H:%M', time.localtime(p.created_at))}")
                print(f"图 {len(p.pics)}  视频 {len(p.videos)}  链接 {len(links)}")
                if p.pics:
                    print(f"  原始: {p.pics[0]}")
                print("  正文:", compose.clean(p.text)[:200].replace("\n", " / "))
                for l in links:
                    print(f"  → {l}")
        except Exception as e:
            print(f"! [{uid}] {type(e).__name__}: {e}")
            continue
    return 0


def cmd_uid(cfg: dict, args) -> int:
    """管理监控账号列表（直接改 config.json）。"""
    path = Path(args.config) if getattr(args, "config", "") else C.CONFIG_PATH
    raw = json.loads(path.read_text(encoding="utf-8"))
    cur = C.weibo_uids(raw)
    w = raw.setdefault("weibo", {})

    def save(new: list[str]) -> None:
        w["uids"] = new
        w["uid"] = new[0] if new else ""
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(raw, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(path)

    if args.action == "list":
        if not cur:
            print("账号列表是空的")
            return 0
        for i, u in enumerate(cur, 1):
            print(f"  {i}. {u}{'   ← 兼容位 uid' if u == w.get('uid') else ''}")
        print(f"共 {len(cur)} 个")
        return 0

    if args.action == "add":
        if not args.value:
            print("! 用法: run.py uid add 7982893314 https://weibo.com/u/1234567890")
            return 2
        added = []
        for raw_one in args.value:
            u = C.norm_uid(raw_one)
            if not u:
                print(f"! 认不出: {raw_one}")
                continue
            if u in cur or u in added:
                print(f"= 已存在: {u}")
                continue
            added.append(u)
        if not added:
            return 1
        save(cur + added)
        print("已添加: " + ", ".join(added) + f"（共 {len(cur) + len(added)} 个）")
        return 0

    if args.action == "del":
        targets = {C.norm_uid(x) for x in (args.value or [])}
        targets.discard("")
        if not targets:
            print("! 用法: run.py uid del 7982893314")
            return 2
        rest = [u for u in cur if u not in targets]
        if len(rest) == len(cur):
            print("! 列表里没有这些账号")
            return 1
        if not rest:
            print("! 至少要留一个账号")
            return 1
        save(rest)
        print(f"已移除，剩 {len(rest)} 个")
        return 0

    return 0


def cmd_once(cfg: dict, args) -> int:
    if args.dry:
        cfg["runtime"]["dry_run"] = True
    p = Pipeline(cfg)
    try:
        results = p.run_once(max_posts=args.limit)
    finally:
        p.close()
    print("\n结果：")
    for r in results:
        print(f"  {r.status:<12} {r.mid}  {r.detail[:100]}  {r.tweet_url}".rstrip())
    return 0


def cmd_watch(cfg: dict, args) -> int:
    # 起轮询前先把「能不能发」喊出来：X 凭证缺失时每帖都会走到发帖才失败，
    # 早一步提示省得看着日志一头雾水（转存仍然照做，只是发不出去）。
    # 走 logging 而不是 print：后台无窗口启动时 stdout 是黑洞，只有 run.log 留得下。
    log = logging.getLogger("pipeline")
    ok_x, msg_x = make_poster(cfg).check()
    if cfg["runtime"].get("dry_run"):
        log.warning("dry_run=true：抓取/判重/入库/下图/提链接/组文案都走，但不转存、不发帖")
    elif not ok_x:
        log.warning("X 配置不完整（%s）：网盘转存照做，发帖会失败。配上 cookie 后跑 python run.py test-x 验证", msg_x)
    p = Pipeline(cfg)
    try:
        p.watch()
    except KeyboardInterrupt:
        print("\n已停止")
    finally:
        p.close()
    return 0


def cmd_test_x(cfg: dict, args) -> int:
    ok, msg = make_poster(cfg).check()
    if not ok:
        print(f"! X 配置不完整：{msg}")
        return 2
    imgs = [Path(p) for p in args.image] if args.image else []
    text = args.text or f"pipeline smoke test {time.strftime('%Y-%m-%d %H:%M:%S')}"
    res = make_poster(cfg).post(text, imgs)
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if res.get("ok") else 1


def cmd_test_quark(cfg: dict, args) -> int:
    q = Quark(cfg)
    ok, msg = q.available()
    if not ok:
        print(f"! {msg}")
        return 2
    if not q.authed():
        print("! 夸克未授权，先在对话里执行一次夸克登录")
        return 2
    res = q.transfer_and_share(args.url, args.code or "", title=args.title or "测试转存")
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if res.get("ok") else 1


def cmd_test_netdisk(cfg: dict, args) -> int:
    n = netdisk.Netdisk(cfg)
    provider = netdisk.provider_of(args.url)
    if not provider:
        print(f"! 不认识的网盘域名: {args.url}")
        print("  认识的有: " + ", ".join(sorted(netdisk.HOSTMAP)))
        return 2
    print(f"→ provider={provider} 启用={provider in n.enabled}")
    t0 = time.time()
    res = n.transfer(args.url, args.code or "", title=args.title or "测试转存")
    res["elapsed"] = round(time.time() - t0, 1)
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if res.get("ok") else 1


def cmd_netdisk_status(cfg: dict, args) -> int:
    n = netdisk.Netdisk(cfg)
    print(json.dumps(n.status(), ensure_ascii=False, indent=2))
    return 0


def cmd_pool(cfg: dict, args) -> int:
    p = CookiePool(cfg["runtime"]["db"])
    if args.action == "add":
        if not args.value:
            print("! 用法: run.py pool add 'SUB=...; SCF=...' --label 号A")
            return 2
        ok, msg = p.add(args.value, args.label)
        print(msg)
        return 0 if ok else 1
    if args.action == "list":
        st = p.stats()
        if not st:
            print("池子是空的")
            return 0
        print(f"{'ID':<4}{'备注':<14}{'状态':<10}{'成功':>4}{'失败':>4}  最近错误")
        now = int(time.time())
        for s in st:
            extra = f"（冷却 {max(0, s.cooldown_until - now) // 60}m）" if s.status == "cooldown" else ""
            print(f"{s.id:<4}{s.label:<14}{s.status + extra:<10}{s.ok_count:>4}"
                  f"{s.fail_count:>4}  {s.last_error[:40]}")
        print(json.dumps(p.count(), ensure_ascii=False))
        return 0
    if args.action == "test":
        wb = WeiboClient(cookie="", uid=cfg["weibo"].get("uid", ""),
                         min_interval=0.5, pool=p, max_switch=3)
        try:
            prof = wb.profile(cfg["weibo"].get("uid", ""))
            print(f"✓ {prof.get('screen_name')} / 粉丝 {prof.get('followers_count')}")
            return 0
        except Exception as e:
            print(f"✗ {type(e).__name__}: {e}")
            return 1
    if args.action == "revive":
        if not args.value.isdigit():
            print("! 用法: run.py pool revive <id>")
            return 2
        p.revive(int(args.value))
        print("已复活")
        return 0
    return 0


def cmd_share_watch(cfg: dict, args) -> int:
    """扫源分享链接有没有更新；--apply 时把新增文件补进上次转存目录。"""
    from src.pkwatch import apply_events_any, make_watcher
    from src.store import Store
    s = Store(cfg["runtime"]["db"])
    w = make_watcher(cfg, s)
    if args.depth is not None and hasattr(w, "depth"):
        w.depth = args.depth
    urls = [args.url] if args.url else None
    t0 = time.time()
    events = w.scan(limit=args.limit, urls=urls)
    if args.apply:
        apply_events_any(w, s, events)
    s.set_kv("share_watch_last", str(int(time.time())))
    print(f"扫描 {len(events)} 条链接，耗时 {time.time() - t0:.1f}s\n")
    for ev in events:
        head = {"baseline": "建档", "updated": "有更新", "unchanged": "无变化",
                "dead": "已失效", "error": "出错"}.get(ev["kind"], ev["kind"])
        print(f"[{head}] {ev['url']}  {ev.get('title') or ''}")
        if ev.get("detail"):
            print(f"        {ev['detail']}")
        for f in (ev.get("files") or [])[:12]:
            print(f"        · {f.get('name')}  {f.get('size')} B")
        if ev.get("applied") is not None:
            print(f"        补转：{'成功' if ev['applied'] else '失败'}"
                  f" {ev.get('apply_msg') or ''}")
            if ev.get("share_url"):
                print(f"        新分享：{ev['share_url']}")
    s.close()
    return 0


def cmd_web(cfg: dict, args) -> int:
    from webui.app import app
    w = cfg.get("webui", {})
    host = args.host or w.get("host", "127.0.0.1")
    port = args.port or int(w.get("port", 8791))
    print(f"\n  管理页  http://{host}:{port}\n  停止    Ctrl+C\n", flush=True)
    app.run(host=host, port=port, debug=False, threaded=True)
    return 0


def cmd_revive(cfg: dict, args) -> int:
    """把被时间窗判死的帖捞回来（expired → new）。

    旧版按固定时间窗过滤，博主发帖间隔大于窗口时整批被判 expired；
    这些帖还在库里，只是状态死了。捞回来就能重新走转存 + 发帖。
    """
    from src.store import Store
    s = Store(cfg["runtime"]["db"])
    cutoff = int(time.time() - args.minutes * 60) if args.minutes > 0 else 0
    sql = "SELECT mid, created_at FROM posts WHERE status='expired'"
    params: tuple = ()
    if cutoff:
        sql += " AND created_at>=?"
        params = (cutoff,)
    rows = s.conn.execute(sql + " ORDER BY created_at DESC", params).fetchall()
    if not rows:
        print("没有 expired 的帖，不用恢复")
        s.close()
        return 0
    scope = f"最近 {args.minutes:g} 分钟" if cutoff else "全部"
    print(f"命中 {len(rows)} 条 expired（范围：{scope}）")
    for r in rows[:15]:
        ts = int(r["created_at"] or 0)
        print("  ", time.strftime("%m-%d %H:%M", time.localtime(ts)) if ts else "时间未知",
              r["mid"])
    if len(rows) > 15:
        print(f"   ... 另外 {len(rows) - 15} 条")
    if not args.yes:
        print("\n只预览。确认恢复加 --yes")
        s.close()
        return 0
    for r in rows:
        s.set_post_status(r["mid"], "new", "")
    print(f"已恢复 {len(rows)} 条为 new，下一轮按发布时间从早到晚处理")
    s.close()
    return 0


def cmd_stats(cfg: dict, args) -> int:
    from src.store import Store
    s = Store(cfg["runtime"]["db"])
    print("posts:", s.stats())
    rows = s.conn.execute(
        "SELECT mid,status,attempts,substr(COALESCE(error,''),1,90) e FROM posts "
        "ORDER BY updated_at DESC LIMIT 15").fetchall()
    for r in rows:
        print(f"  {r['status']:<11} try={r['attempts']} {r['mid']} {r['e']}")
    s.close()
    return 0


def cmd_selftest(cfg: dict, args) -> int:
    fails = 0

    def check(name: str, got, want):
        nonlocal fails
        ok = got == want
        print(f"  {'PASS' if ok else 'FAIL'}  {name}")
        if not ok:
            print(f"        got : {got}\n        want: {want}")
            fails += 1

    print("[1] 去水印 URL")
    check("mw690 → large",
          media.unwatermark("https://wx2.sinaimg.cn/mw690/006abc.jpg"),
          "https://wx2.sinaimg.cn/large/006abc.jpg")
    check("orj360 → large",
          media.unwatermark("https://wx1.sinaimg.cn/orj360/006abc.jpg"),
          "https://wx1.sinaimg.cn/large/006abc.jpg")
    check("裁剪参数剥离",
          media.unwatermark("https://wx3.sinaimg.cn/thumb150/006abc.jpg!/fw/600"),
          "https://wx3.sinaimg.cn/large/006abc.jpg")
    check("http 升级 https",
          media.unwatermark("http://wx4.sinaimg.cn/wap720/006abc.jpg"),
          "https://wx4.sinaimg.cn/large/006abc.jpg")
    check("非微博域名不动",
          media.unwatermark("https://example.com/a/b.jpg"),
          "https://example.com/a/b.jpg")

    print("[2] 网盘链接提取")
    t1 = "链接: https://pan.quark.cn/s/abc123def 提取码: 6x9k 复制这条信息"
    ls = linkx.extract_links(t1, expand=False)
    check("夸克 + 提取码", (ls[0].provider, ls[0].url, ls[0].passcode),
          ("quark", "https://pan.quark.cn/s/abc123def", "6x9k"))
    t2 = "百度网盘 https://pan.baidu.com/s/1AbCd-Ef 密码：ab12"
    ls = linkx.extract_links(t2, expand=False)
    check("百度 + 密码", (ls[0].provider, ls[0].passcode), ("baidu", "ab12"))
    t3 = "https://pan.quark.cn/s/xyz789?pwd=9988"
    ls = linkx.extract_links(t3, expand=False)
    check("URL 内嵌 pwd", ls[0].passcode, "9988")
    t4 = "今天吃了个火锅，很好吃"
    check("无链接返回空", linkx.extract_links(t4, expand=False), [])

    print("[3] X 文案权重")
    check("纯中文 140 字 ≈ 280 权重", compose.weighted_len("中" * 140), 280)
    check("链接按 23 计", compose.weighted_len("a" * 10 + " https://example.com/x"), 34)
    long_text = "字" * 400
    out = compose.truncate_weighted(long_text, 100)
    check("截断后不超限", compose.weighted_len(out) <= 100, True)

    print("[4] Cookie 池与网盘调度")
    from src import cookiepool as cp
    check("池子空时不崩", isinstance(cp.CookiePool(cfg["runtime"]["db"]).count(), dict), True)
    check("域名判夸克", netdisk.provider_of("https://pan.quark.cn/s/x"), "quark")
    check("UC 也算夸克", netdisk.provider_of("https://drive.uc.cn/s/abc"), "quark")
    # 开了网盘管家桥接之后百度/迅雷也能自动转存；没开就还是「认得但不转」
    _nd = netdisk.Netdisk(cfg)
    check("百度支持状态跟随桥接开关", _nd.supports("baidu"), bool(_nd.pk_ok))
    check("阿里仍然不自动转存", _nd.supports("aliyun"), False)
    check("未知域名返回空", netdisk.provider_of("https://example.com/x"), "")

    print("[5] 多账号归一")
    check("纯数字", C.norm_uid("7982893314"), "7982893314")
    check("主页链接", C.norm_uid("https://weibo.com/u/1234567890"), "1234567890")
    check("uid: 前缀", C.norm_uid("uid:5555555555"), "5555555555")
    check("带查询串", C.norm_uid("https://weibo.com/7982893314?is_all=1"), "7982893314")
    check("垃圾串被拒", C.norm_uid("hello"), "")
    uids = C.weibo_uids({"weibo": {"uids": ["7982893314", "https://weibo.com/u/1111111111"],
                                  "uid": "7982893314"}})
    check("uids 去重保序", uids, ["7982893314", "1111111111"])
    check("uids 为空时回落 uid", C.weibo_uids({"weibo": {"uid": "2222222222"}}), ["2222222222"])

    print("[6] 去重与时间窗")
    from src.store import Store as _S
    check("同文案同图 → 同指纹",
          _S.fingerprint("好资源 快取", ["https://wx1.sinaimg.cn/large/001.jpg"]),
          _S.fingerprint("好资源 快取 ", ["https://wx2.sinaimg.cn/orj360/999.jpg"]))
    check("换文案 → 不同指纹",
          _S.fingerprint("资源A") == _S.fingerprint("资源B"), False)
    check("纯图博用图片名兜底", bool(_S.fingerprint("", ["https://wx1.sinaimg.cn/large/001.jpg"])), True)
    check("空内容不生成指纹", _S.fingerprint(""), "")
    _w = cfg["weibo"]
    check("时间窗在 1~1440 分钟", 1 <= float(_w.get("max_age_minutes", 10)) <= 1440, True)
    check("轮询间隔在 60~3600s", 60 <= int(cfg["runtime"].get("poll_interval", 120)) <= 3600, True)

    print("[7] 夸克多账号")
    from src import quark as qm
    accs = qm.list_accounts(cfg)
    check("账号列表非空", len(accs) >= 1, True)
    check("每个账号都有 CLI 路径", all(a.get("cli") for a in accs), True)
    check("CLI 文件都存在",
          all(Path(a["cli"]).is_file() for a in accs if a.get("cli")), True)
    _act = cfg["netdisk"].get("active_account") or ""
    check("active_account 指向真实账号",
          (not _act) or any(a["id"] == _act for a in accs), True)
    # 副本隔离是整套多账号的地基：新副本拿到的必须是「未登录」，不能串到主号
    _tmp = "_selftest"
    try:
        qm.remove_profile(cfg, _tmp)
        _acc = qm.create_profile(cfg, _tmp, "自测",
                                 cfg["netdisk"].get("quark_cli", ""))
        _q2 = qm.Quark(cfg, _acc)
        check("副本 CLI 可执行", _q2.available()[0], True)
        check("副本登录态独立（未登录）", _q2.authed(), False)
    except Exception as e:
        check(f"副本隔离测试（{type(e).__name__}: {e}）", False, True)
    finally:
        qm.remove_profile(cfg, _tmp)

    print("[8] 依赖与配置")
    check("夸克 CLI 存在", Quark(cfg).available()[0], True)
    check(f"监控账号 {len(C.weibo_uids(cfg))} 个",
          len(C.weibo_uids(cfg)) >= 1, True)
    nd = netdisk.Netdisk(cfg)
    pool_cnt = CookiePool(cfg["runtime"]["db"]).count().get("total", 0)
    if pool_cnt:
        check(f"微博 Cookie 池有 {pool_cnt} 条", True, True)
    else:
        check("微博 cookie 已填（池子空时用）", bool(cfg["weibo"].get("cookie")), True)
    xok, xmsg = make_poster(cfg).check()
    check(f"X 凭证（{xmsg}）", xok, True)

    print(f"\n{'全部通过' if fails == 0 else f'{fails} 项未通过'}")
    return 0 if fails == 0 else 1


def main() -> int:
    ap = argparse.ArgumentParser(description="微博 → 夸克 → X 流水线")
    ap.add_argument("--config", default=str(ROOT / "config.json"))
    ap.add_argument("-v", "--quiet", action="store_true", help="只写日志文件")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("fetch"); p.add_argument("--pages", type=int, default=1)
    p.add_argument("--limit", type=int, default=5)
    p = sub.add_parser("once"); p.add_argument("--limit", type=int, default=10)
    p.add_argument("--dry", action="store_true")
    sub.add_parser("watch")
    p = sub.add_parser("dry"); p.add_argument("--limit", type=int, default=10)
    p = sub.add_parser("test-x"); p.add_argument("--text", default="")
    p.add_argument("--image", action="append", default=[])
    p = sub.add_parser("test-quark"); p.add_argument("url")
    p.add_argument("--code", default=""); p.add_argument("--title", default="")
    p = sub.add_parser("test-netdisk"); p.add_argument("url")
    p.add_argument("--code", default=""); p.add_argument("--title", default="")
    sub.add_parser("netdisk-status")
    p = sub.add_parser("web"); p.add_argument("--port", type=int, default=0)
    p.add_argument("--host", default="")
    p = sub.add_parser("pool")
    p.add_argument("action", nargs="?", default="list",
                   choices=["list", "add", "test", "revive"])
    p.add_argument("value", nargs="?", default="")
    p.add_argument("--label", default="")
    p = sub.add_parser("uid")
    p.add_argument("action", nargs="?", default="list", choices=["list", "add", "del"])
    p.add_argument("value", nargs="*", default=[])
    p = sub.add_parser("revive")
    p.add_argument("--minutes", type=float, default=0, help="只恢复最近 N 分钟内的，0=全部")
    p.add_argument("--yes", action="store_true", help="真的执行；不加只预览")
    p = sub.add_parser("share-watch", help="扫源分享链接有没有更新")
    p.add_argument("--limit", type=int, default=20, help="本轮最多扫几条链接")
    p.add_argument("--url", default="", help="只扫这一条")
    p.add_argument("--depth", type=int, default=None, help="递归深度，默认取配置（1）")
    p.add_argument("--apply", action="store_true",
                   help="检测到更新就把新增文件补进上次转存目录，并重发分享")
    sub.add_parser("stats")
    sub.add_parser("selftest")

    args = ap.parse_args()
    cfg = C.load(args.config)
    setup_log(cfg, verbose=not args.quiet)

    if args.cmd == "fetch":
        return cmd_fetch(cfg, args)
    if args.cmd == "once":
        return cmd_once(cfg, args)
    if args.cmd == "dry":
        args.dry = True
        return cmd_once(cfg, args)
    if args.cmd == "watch":
        return cmd_watch(cfg, args)
    if args.cmd == "test-x":
        return cmd_test_x(cfg, args)
    if args.cmd == "test-quark":
        return cmd_test_quark(cfg, args)
    if args.cmd == "test-netdisk":
        return cmd_test_netdisk(cfg, args)
    if args.cmd == "netdisk-status":
        return cmd_netdisk_status(cfg, args)
    if args.cmd == "web":
        return cmd_web(cfg, args)
    if args.cmd == "pool":
        return cmd_pool(cfg, args)
    if args.cmd == "uid":
        return cmd_uid(cfg, args)
    if args.cmd == "stats":
        return cmd_stats(cfg, args)
    if args.cmd == "revive":
        return cmd_revive(cfg, args)
    if args.cmd == "share-watch":
        return cmd_share_watch(cfg, args)
    if args.cmd == "selftest":
        return cmd_selftest(cfg, args)
    return 1


if __name__ == "__main__":
    sys.exit(main())
