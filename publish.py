#!/usr/bin/env python3
"""从云端采集服务生成静态快照，并发布/更新到 doubao 网页应用。

用法: python3 publish.py [--no-deploy]
"""
import base64, json, pathlib, re, subprocess, sys, time, urllib.request

BASE = pathlib.Path(__file__).resolve().parent
SRC = BASE / "dashboard.html"
OUT = BASE / "publish" / "index.html"
ASSETS = BASE / "assets"
APP_ID = "app_17k6gv2wm2n"
API = "http://127.0.0.1:8777"
LARK = "/home/user/vm/resource-loader/bin/lark-cli"
RANGES = ["1h", "6h", "24h", "7d", "all"]


def get(path):
    with urllib.request.urlopen(API + path, timeout=20) as r:
        return json.loads(r.read().decode("utf-8"))


def main():
    state = get("/api/state")
    hist = {r: get("/api/history?range=" + r) for r in RANGES}
    events = get("/api/events?limit=300")

    # 头像内联成 data URI，避免发布后取不到 /assets
    for acc in state.get("accounts", []):
        src = acc.get("avatar") or ""
        m = re.search(r"avatar_(\d+)\.jpg", src)
        p = ASSETS / ("avatar_%s.jpg" % m.group(1)) if m else None
        if p and p.exists():
            b64 = base64.b64encode(p.read_bytes()).decode()
            acc["avatar"] = "data:image/jpeg;base64," + b64

    cutoff = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())
    payload = json.dumps(
        {"state": state, "hist": hist, "events": events}, ensure_ascii=False, separators=(",", ":")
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
        raise SystemExit("找不到脚本锚点，dashboard.html 结构可能已变")
    html = html.replace(anchor, inject + anchor, 1)
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(html, encoding="utf-8")
    size = OUT.stat().st_size
    print("snapshot %s  %.1f KB  cutoff %s" % (OUT, size / 1024, cutoff))
    for acc in state["accounts"]:
        print("  %s %s" % (acc["name"], acc["follower"]))

    if "--no-deploy" in sys.argv:
        return 0

    r = subprocess.run(
        [LARK, "apps", "+deploy", "--file-path", "./index.html", "--app-id", APP_ID],
        cwd=str(OUT.parent), capture_output=True, text=True, timeout=180,
    )
    print(r.stdout.strip()[:600], r.stderr.strip()[:400])
    try:
        res = json.loads(r.stdout)
        rid = res["data"]["release_id"]
    except Exception:
        print("[deploy] 无法解析返回，视为失败")
        return 1
    for _ in range(20):
        time.sleep(5)
        chk = subprocess.run(
            [LARK, "apps", "+release-get", "--app-id", APP_ID, "--release-id", rid],
            capture_output=True, text=True, timeout=90,
        )
        try:
            st = json.loads(chk.stdout)["data"]["status"]
        except Exception:
            st = "unknown"
        if st in ("finished", "failed"):
            print("[deploy] release %s %s" % (rid, st))
            return 0 if st == "finished" else 1
    print("[deploy] release %s 超时未完成" % rid)
    return 1


if __name__ == "__main__":
    sys.exit(main())
