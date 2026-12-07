#!/usr/bin/env python3
"""从本地采集服务生成静态快照，并发布/更新到 doubao 网页应用。

Windows 版：lark-cli 自动定位，stdout/stderr 落到临时文件（避开管道截断）。
用法: python publish_win.py [--no-deploy]
"""
import base64
import glob
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request

BASE = pathlib.Path(__file__).resolve().parent
SRC = BASE / "dashboard.html"
OUT = BASE / "publish" / "index.html"
ASSETS = BASE / "assets"
APP_ID = "app_17k6gv2wm2n"
API = "http://127.0.0.1:8777"
RANGES = ["1h", "6h", "24h", "7d", "all"]


def find_lark():
    patterns = [
        os.path.expandvars(
            r"%LOCALAPPDATA%\DoubaoWork\User Data\Default\sandbox_envs_dir\envs\*\override_dlcs\lark-cli.exe"
        ),
        os.path.expandvars(r"%LOCALAPPDATA%\DoubaoWork\User Data\Default\lark-cli.exe"),
        "/home/user/vm/resource-loader/bin/lark-cli",
    ]
    for pat in patterns:
        hits = sorted(glob.glob(pat))
        if hits:
            return hits[-1]
    return shutil.which("lark-cli") or "lark-cli"


LARK = find_lark()


def get(path):
    with urllib.request.urlopen(API + path, timeout=20) as r:
        return json.loads(r.read().decode("utf-8"))


def run_to_file(cmd, cwd, timeout):
    tmpdir = pathlib.Path(tempfile.gettempdir())
    out = tmpdir / "lark_deploy.json"
    err = tmpdir / "lark_deploy.err"
    with open(out, "w", encoding="utf-8", errors="replace") as fo, open(
        err, "w", encoding="utf-8", errors="replace"
    ) as fe:
        subprocess.run(cmd, cwd=cwd, stdout=fo, stderr=fe, timeout=timeout)
    return out, err


def main():
    state = get("/api/state")
    hist = {r: get("/api/history?range=" + r) for r in RANGES}
    events = get("/api/events?limit=300")

    for acc in state.get("accounts", []):
        src = acc.get("avatar") or ""
        m = re.search(r"avatar_(\d+)\.jpg", src)
        p = ASSETS / ("avatar_%s.jpg" % m.group(1)) if m else None
        if p and p.exists():
            acc["avatar"] = "data:image/jpeg;base64," + base64.b64encode(p.read_bytes()).decode()

    cutoff = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())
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
        print("[publish] 找不到注入锚点，dashboard.html 结构可能已变")
        return 1
    html = html.replace(anchor, inject + anchor, 1)
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(html, encoding="utf-8")
    print("snapshot %s  %.1f KB  cutoff %s" % (OUT, OUT.stat().st_size / 1024, cutoff))
    for acc in state["accounts"]:
        print("  %s %s" % (acc["name"], acc["follower"]))

    if "--no-deploy" in sys.argv:
        return 0

    print("lark-cli: %s" % LARK)
    out_f, err_f = run_to_file(
        [LARK, "apps", "+deploy", "--file-path", "./index.html", "--app-id", APP_ID, "--as", "user"],
        cwd=str(OUT.parent),
        timeout=180,
    )
    out = out_f.read_text(encoding="utf-8", errors="replace")
    err = err_f.read_text(encoding="utf-8", errors="replace")
    print(out.strip()[:600], err.strip()[:400])
    rid = None
    try:
        rid = json.loads(out)["data"]["release_id"]
    except Exception:
        m = re.search(r"release (\d{6,}) accepted", err)
        if m:
            rid = m.group(1)
            print("[deploy] stdout 不完整，改从 stderr 取 release %s" % rid)
        else:
            print("[deploy] 无法解析返回，视为失败")
            return 1

    for _ in range(20):
        time.sleep(5)
        out_f, _ = run_to_file(
            [LARK, "apps", "+release-get", "--app-id", APP_ID, "--release-id", rid, "--as", "user"],
            cwd=None,
            timeout=90,
        )
        try:
            st = json.loads(out_f.read_text(encoding="utf-8", errors="replace"))["data"]["status"]
        except Exception:
            st = "unknown"
        if st in ("finished", "failed"):
            print("[deploy] release %s %s" % (rid, st))
            return 0 if st == "finished" else 1
    print("[deploy] release %s 超时未完成" % rid)
    return 1


if __name__ == "__main__":
    sys.exit(main())
