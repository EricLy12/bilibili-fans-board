#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""无服务环境下直接读 SQLite 生成静态单文件看板（供 GitHub Actions 使用）。

用法:
  python build_static.py --out public/index.html
  python build_static.py --out public/index.html --fetch   # 先采集一轮再生成
"""
import argparse
import base64
import json
import pathlib
import re
import sys
import time
from datetime import datetime, timedelta, timezone

BASE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(BASE))

import monitor  # noqa: E402

RANGES = ["1h", "6h", "24h", "7d", "all"]
SRC = BASE / "dashboard.html"
ASSETS = BASE / "assets"
STALE_LIMIT = 3 * 3600  # 超过 3 小时没有新样本则标记异常


def collect(cfg, m):
    """串行采集一轮，账号间错峰。"""
    ok = 0
    for acc in cfg["accounts"]:
        uid = acc["uid"]
        try:
            follower, following = m.fetch(uid)
            m.record(uid, follower, following)
            print("[fetch] %s(%s) follower=%d" % (acc["name"], uid, follower))
            ok += 1
        except Exception as exc:
            print("[fetch] %s(%s) 失败: %s" % (acc["name"], uid, exc))
        time.sleep(monitor.ACCOUNT_JITTER)
    m.requests = ok
    return ok


def fix_health(cfg, m):
    """把内存里的健康状态按数据新鲜度归位，避免显示虚假的 starting。"""
    now = time.time()
    for acc in cfg["accounts"]:
        st = m._st(acc["uid"])
        age = now - (st["last_success_ts"] or 0)
        if st["last_success_ts"] and age <= STALE_LIMIT:
            st["status"] = "ok"
            st["last_error"] = ""
        else:
            st["status"] = "error"
            st["last_error"] = "数据已超过 %d 小时未更新" % (STALE_LIMIT // 3600)
    m.cycle_started = now


def inline_avatars(state):
    for acc in state.get("accounts", []):
        m = re.search(r"avatar_(\d+)\.jpg", acc.get("avatar") or "")
        if not m:
            continue
        p = ASSETS / ("avatar_%s.jpg" % m.group(1))
        if p.exists():
            acc["avatar"] = "data:image/jpeg;base64," + base64.b64encode(p.read_bytes()).decode()


def render(state, hist, events, out_path):
    UTC8 = timezone(timedelta(hours=8))
    cutoff = datetime.now(UTC8).strftime("%Y-%m-%d %H:%M:%S")
    payload = json.dumps(
        {"state": state, "hist": hist, "events": events},
        ensure_ascii=False,
        separators=(",", ":"),
    )
    inject = (
        "<script>\n"
        "window.__SNAPSHOT__={cutoff:%s};\n"
        "window.__SNAP__=%s;\n"
        "(function(){var S=window.__SNAP__,orig=window.fetch;\n"
        "function R(o){return Promise.resolve(new Response(JSON.stringify(o),"
        "{status:200,headers:{'Content-Type':'application/json'}}));}\n"
        "window.fetch=function(input,init){\n"
        "  var url=typeof input==='string'?input:((input&&input.url)||'');\n"
        "  var u;try{u=new URL(url,location.href);}catch(e){return orig.apply(window,arguments);}\n"
        "  var p=u.pathname,q=u.searchParams;\n"
        "  if(p==='/api/state')return R(S.state);\n"
        "  if(p==='/api/history'){var r=q.get('range')||'all';return R(S.hist[r]||S.hist.all);}\n"
        "  if(p==='/api/events')return R(S.events);\n"
        "  if(p==='/api/refresh')return R({ok:true,skipped:'snapshot'});\n"
        "  if(p==='/api/config')return R({ok:false,error:'快照模式不可修改'});\n"
        "  return orig.apply(window,arguments);};\n"
        "})();\n"
        "</script>\n"
    ) % (json.dumps(cutoff), payload)

    html = SRC.read_text(encoding="utf-8")
    anchor = '<script>\n"use strict";'
    if anchor not in html:
        print("[build] 找不到注入锚点，dashboard.html 结构可能已变")
        return False
    html = html.replace(anchor, inject + anchor, 1)

    out_path = pathlib.Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(html, encoding="utf-8")
    print("[build] %s  %.1f KB  cutoff %s" % (out_path, out_path.stat().st_size / 1024, cutoff))
    return True


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="public/index.html")
    ap.add_argument("--fetch", action="store_true", help="先生成前采集一轮")
    args = ap.parse_args()

    cfg = monitor.load_config()
    m = monitor.Monitor(cfg)

    if args.fetch:
        collect(cfg, m)
    fix_health(cfg, m)

    state = m.state()
    inline_avatars(state)
    hist = {r: m.history(r) for r in RANGES}
    events = m.events(300)

    ok = render(state, hist, events, args.out)

    # WAL 合并回主库，保证 data/fans.db 单个文件就包含全部数据
    try:
        import sqlite3
        con = sqlite3.connect(str(monitor.DB_PATH))
        con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        con.close()
    except Exception as exc:
        print("[build] wal checkpoint 跳过: %s" % exc)

    for acc in state["accounts"]:
        print("  %s  follower=%s  rank=%s" % (acc["name"], acc["follower"], acc.get("rank")))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
