#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
B站粉丝对比监控 · 本地桌面看板服务

零第三方依赖，仅使用 Python 标准库。
- 后台线程定时轮询多个 B站账号的公开接口 x/relation/stat
- SQLite 按账号持久化样本与每一次粉丝变动
- 本地 HTTP 服务提供看板页面与 JSON API
- 自动以「独立应用窗口」拉起 Edge / Chrome，像原生桌面小工具

启动: python monitor.py           (启动服务并打开看板窗口)
      python monitor.py --daemon  (仅后台采集，不打开窗口)
"""

import argparse
import csv
import io
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.request
from contextlib import contextmanager, closing
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse, parse_qs

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

BASE = Path(__file__).resolve().parent
DATA_DIR = BASE / "data"
ASSET_DIR = BASE / "assets"
BACKUP_DIR = DATA_DIR / "backups"
CONFIG_PATH = BASE / "config.json"
DB_PATH = Path(os.environ["FB_DB_PATH"]) if os.environ.get("FB_DB_PATH") else (DATA_DIR / "fans.db")
HTML_PATH = BASE / "dashboard.html"
AVATAR_PATH = ASSET_DIR / "avatar.jpg"          # 兼容旧缓存

DEFAULT_ACCOUNTS = [
    {
        "uid": 470975453,
        "name": "RIGOL普源",
        "official": "普源精电科技股份有限公司",
        "tag": "主账号",
    },
    {
        "uid": 584845173,
        "name": "鼎阳科技",
        "official": "鼎阳科技官方账号",
        "tag": "对比",
    },
    {
        "uid": 3546817333561470,
        "name": "优利德测试仪器",
        "official": "优利德科技（中国）股份有限公司官方账号",
        "tag": "对比",
    },
]

DEFAULT_CONFIG = {
    "accounts": DEFAULT_ACCOUNTS,
    "port": 8777,
    "interval": 60,
    "targets": [10000, 12000],   # 主账号的粉丝目标（并列展示）
    "notify": True,
    "sound": True,
    "theme": "dark",
}

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)
STAT_API = "https://api.bilibili.com/x/relation/stat?vmid={uid}"
CARD_API = "https://api.bilibili.com/x/web-interface/card?mid={uid}"
MIN_INTERVAL = 15  # 保护 B站接口，间隔不得低于 15 秒
ACCOUNT_JITTER = 1.5  # 多账号之间的错峰间隔（秒）


# --------------------------------------------------------------------------- 配置
def normalize_targets(raw, fallback=None):
    """把目标配置规范化为：正整数、去重、升序、最多 8 个。"""
    items = raw if isinstance(raw, (list, tuple)) else [raw]
    out = []
    for x in items:
        try:
            v = int(x)
        except (TypeError, ValueError):
            continue
        if v > 0:
            out.append(v)
    out = sorted(set(out))[:8]
    return out or list(fallback or [10000])


def normalize_accounts(raw, fallback=None):
    """规范化账号列表：第一个为主账号，其余为对比账号。"""
    out = []
    seen = set()
    for item in raw or []:
        if isinstance(item, (int, str)) and str(item).strip().isdigit():
            item = {"uid": int(item)}
        if not isinstance(item, dict):
            continue
        try:
            uid = int(item.get("uid"))
        except (TypeError, ValueError):
            continue
        if uid <= 0 or uid in seen:
            continue
        seen.add(uid)
        name = str(item.get("name") or "").strip() or f"UID {uid}"
        out.append(
            {
                "uid": uid,
                "name": name,
                "official": str(item.get("official") or "").strip(),
                "tag": str(item.get("tag") or ("主账号" if not out else "对比")).strip(),
            }
        )
    if not out and fallback:
        return normalize_accounts(fallback, None)
    return out


def load_config():
    cfg = dict(DEFAULT_CONFIG)
    if CONFIG_PATH.exists():
        try:
            cfg.update(json.loads(CONFIG_PATH.read_text(encoding="utf-8")))
        except Exception as exc:
            print(f"[warn] config.json 读取失败，使用默认配置: {exc}")
    cfg["interval"] = max(MIN_INTERVAL, int(cfg.get("interval") or 60))
    cfg["targets"] = normalize_targets(cfg.get("targets"), [10000, 12000])

    # 兼容旧版单账号配置：uid / name / official
    if not cfg.get("accounts"):
        legacy = []
        if cfg.get("uid"):
            legacy = [
                {
                    "uid": cfg.get("uid"),
                    "name": cfg.get("name") or f"UID {cfg.get('uid')}",
                    "official": cfg.get("official") or "",
                    "tag": "主账号",
                }
            ]
        cfg["accounts"] = normalize_accounts(legacy or DEFAULT_ACCOUNTS)
    else:
        cfg["accounts"] = normalize_accounts(cfg["accounts"], DEFAULT_ACCOUNTS)

    for k in ("uid", "name", "official", "videos", "avatar_url", "target"):
        cfg.pop(k, None)
    return cfg


def save_config(cfg):
    CONFIG_PATH.write_text(
        json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8"
    )


# --------------------------------------------------------------------------- 数据库
def init_db():
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(DB_PATH, timeout=15)) as con:
        con.execute("PRAGMA journal_mode=WAL")
        con.execute(
            "CREATE TABLE IF NOT EXISTS account_samples ("
            "uid INTEGER NOT NULL, ts INTEGER NOT NULL, follower INTEGER NOT NULL, "
            "following INTEGER DEFAULT 0, PRIMARY KEY(uid, ts))"
        )
        con.execute(
            "CREATE TABLE IF NOT EXISTS account_events ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, uid INTEGER NOT NULL, "
            "ts INTEGER NOT NULL, delta INTEGER NOT NULL, after INTEGER NOT NULL)"
        )
        con.execute(
            "CREATE INDEX IF NOT EXISTS idx_samples_uid_ts ON account_samples(uid, ts)"
        )
        con.execute(
            "CREATE INDEX IF NOT EXISTS idx_events_uid_ts ON account_events(uid, ts)"
        )
        con.commit()


def migrate_legacy(main_uid):
    """把旧版单账号表（samples / events）迁入多账号表，只执行一次。"""
    with closing(sqlite3.connect(DB_PATH, timeout=15)) as con:
        tables = {
            r[0]
            for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        if "samples" not in tables:
            return
        old_n = con.execute("SELECT COUNT(*) FROM samples").fetchone()[0]
        new_n = con.execute("SELECT COUNT(*) FROM account_samples").fetchone()[0]
        if not old_n or new_n:
            return
        BACKUP_DIR.mkdir(parents=True, exist_ok=True)
        snap = BACKUP_DIR / f"fans_before_multi_{datetime.now():%Y%m%d_%H%M%S}.db"
        try:
            with closing(sqlite3.connect(snap)) as bk:
                con.backup(bk)
        except Exception as exc:
            print(f"[warn] 迁移前备份失败（继续迁移）: {exc}")
        with con:
            con.execute(
                "INSERT OR IGNORE INTO account_samples(uid, ts, follower, following) "
                "SELECT ?, ts, follower, following FROM samples",
                (main_uid,),
            )
            if "events" in tables:
                con.execute(
                    "INSERT INTO account_events(uid, ts, delta, after) "
                    "SELECT ?, ts, delta, after FROM events ORDER BY id",
                    (main_uid,),
                )
        print(f"[ok] 旧数据已迁移到多账号表：{old_n} 个样本（UID {main_uid}）")


@contextmanager
def db():
    con = sqlite3.connect(DB_PATH, timeout=15, check_same_thread=False)
    try:
        with con:
            yield con
    finally:
        con.close()


def day_start(ts=None):
    d = datetime.fromtimestamp(ts or time.time())
    return datetime(d.year, d.month, d.day).timestamp()


def avatar_file(uid):
    return ASSET_DIR / f"avatar_{int(uid)}.jpg"


# --------------------------------------------------------------------------- 采集
class Monitor:
    def __init__(self, cfg):
        self.cfg = cfg
        self.lock = threading.RLock()
        self.stop_flag = threading.Event()
        self.wake = threading.Event()
        self.requests = 0
        self.cycle_started = time.time()
        self.states = {}
        init_db()
        migrate_legacy(self.cfg["accounts"][0]["uid"])
        self._load_last()

    # ---- 状态 ----
    def _st(self, uid):
        uid = int(uid)
        st = self.states.get(uid)
        if st is None:
            st = {
                "uid": uid,
                "status": "starting",
                "last_error": "",
                "last_success_ts": 0,
                "last_follower": None,
                "last_ts": 0,
                "following": None,
                "requests": 0,
            }
            self.states[uid] = st
        return st

    def _load_last(self):
        with db() as con:
            for acc in self.cfg["accounts"]:
                st = self._st(acc["uid"])
                row = con.execute(
                    "SELECT ts, follower, following FROM account_samples "
                    "WHERE uid=? ORDER BY ts DESC LIMIT 1",
                    (acc["uid"],),
                ).fetchone()
                if row:
                    st["last_ts"], st["last_follower"], st["following"] = row
                    st["last_success_ts"] = row[0]

    # ---- 单账号抓取 ----
    def fetch(self, uid):
        url = STAT_API.format(uid=uid)
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": UA,
                "Referer": f"https://space.bilibili.com/{uid}",
                "Accept": "application/json, text/plain, */*",
                "Accept-Language": "zh-CN,zh;q=0.9",
            },
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            obj = json.loads(resp.read().decode("utf-8"))
        if obj.get("code") != 0:
            raise RuntimeError(f"接口返回 code={obj.get('code')} {obj.get('message')}")
        data = obj.get("data") or {}
        follower = data.get("follower")
        if follower is None:
            raise RuntimeError("接口未返回 follower 字段")
        return int(follower), int(data.get("following") or 0)

    def record(self, uid, follower, following):
        ts = int(time.time())
        st = self._st(uid)
        with self.lock, db() as con:
            con.execute(
                "INSERT OR REPLACE INTO account_samples(uid, ts, follower, following) "
                "VALUES(?,?,?,?)",
                (uid, ts, follower, following),
            )
            prev = st["last_follower"]
            if prev is not None and follower != prev:
                con.execute(
                    "INSERT INTO account_events(uid, ts, delta, after) VALUES(?,?,?,?)",
                    (uid, ts, follower - prev, follower),
                )
            st["last_follower"] = follower
            st["last_ts"] = ts
            st["following"] = following
            st["last_success_ts"] = ts
            st["status"] = "ok"
            st["last_error"] = ""
            self.requests += 1

    def loop(self):
        while not self.stop_flag.is_set():
            self.cycle_started = time.time()
            accounts = list(self.cfg["accounts"])
            errors = 0
            for acc in accounts:
                if self.stop_flag.is_set():
                    break
                uid = acc["uid"]
                st = self._st(uid)
                try:
                    self.record(uid, *self.fetch(uid))
                except Exception as exc:
                    errors += 1
                    with self.lock:
                        st["status"] = "error"
                        st["last_error"] = str(exc)
                        st["requests"] += 1
                    print(f"[error] {acc['name']}（{uid}）采集失败: {exc}")
                if len(accounts) > 1:
                    self.stop_flag.wait(ACCOUNT_JITTER)

            wait = max(5.0, self.cfg["interval"] - (time.time() - self.cycle_started))
            if errors and errors == len(accounts):
                # 全部失败时退避，避免被风控
                wait = min(max(wait * 2, 30), 300)
            self.wake.wait(wait)
            self.wake.clear()

    def start(self):
        threading.Thread(target=self.loop, name="collector", daemon=True).start()

    def refresh(self):
        self.wake.set()

    # ---- 聚合查询 ----
    def _delta_since(self, con, uid, since, cur):
        if cur is None:
            return 0
        row = con.execute(
            "SELECT follower FROM account_samples WHERE uid=? AND ts<? "
            "ORDER BY ts DESC LIMIT 1",
            (uid, since),
        ).fetchone()
        if row:
            return cur - row[0]
        row = con.execute(
            "SELECT follower FROM account_samples WHERE uid=? AND ts>=? "
            "ORDER BY ts ASC LIMIT 1",
            (uid, since),
        ).fetchone()
        return (cur - row[0]) if row else 0

    def state(self):
        now = time.time()
        t0 = day_start(now)
        accounts_cfg = list(self.cfg["accounts"])
        main_uid = accounts_cfg[0]["uid"] if accounts_cfg else None
        items = []
        main_follower = None

        for acc in accounts_cfg:
            uid = acc["uid"]
            st = self._st(uid)
            with db() as con:
                cur = con.execute(
                    "SELECT ts, follower, following FROM account_samples "
                    "WHERE uid=? ORDER BY ts DESC LIMIT 1",
                    (uid,),
                ).fetchone()
                prev = con.execute(
                    "SELECT follower FROM account_samples WHERE uid=? "
                    "ORDER BY ts DESC LIMIT 1 OFFSET 1",
                    (uid,),
                ).fetchone()
                first = con.execute(
                    "SELECT ts, follower FROM account_samples WHERE uid=? "
                    "ORDER BY ts ASC LIMIT 1",
                    (uid,),
                ).fetchone()
                today_rows = con.execute(
                    "SELECT follower FROM account_samples WHERE uid=? AND ts>=? "
                    "ORDER BY ts",
                    (uid, t0),
                ).fetchall()
                baseline_row = con.execute(
                    "SELECT follower FROM account_samples WHERE uid=? AND ts<? "
                    "ORDER BY ts DESC LIMIT 1",
                    (uid, t0),
                ).fetchone()
                changes = con.execute(
                    "SELECT COUNT(*) FROM account_events WHERE uid=? AND ts>=?",
                    (uid, t0),
                ).fetchone()[0]
                last_change = con.execute(
                    "SELECT MAX(ts) FROM account_events WHERE uid=?", (uid,)
                ).fetchone()[0]
                samples = con.execute(
                    "SELECT COUNT(*) FROM account_samples WHERE uid=?", (uid,)
                ).fetchone()[0]
                val = cur[1] if cur else None
                d24 = self._delta_since(con, uid, now - 86400, val)
                d7d = self._delta_since(con, uid, now - 7 * 86400, val)

            series = [r[0] for r in today_rows]
            baseline = (
                baseline_row[0]
                if baseline_row
                else (series[0] if series else val)
            )
            today_delta = (val - baseline) if (val is not None and baseline is not None) else 0
            elapsed_h = max((now - t0) / 3600.0, 1 / 60)
            item = {
                "uid": uid,
                "name": acc["name"],
                "official": acc.get("official") or "",
                "tag": acc.get("tag") or ("主账号" if uid == main_uid else "对比"),
                "is_main": uid == main_uid,
                "follower": val,
                "following": cur[2] if cur else None,
                "ts": cur[0] if cur else 0,
                "avatar": f"/assets/avatar_{uid}.jpg",
                "space": f"https://space.bilibili.com/{uid}",
                "stats": {
                    "last_delta": (val - prev[0]) if (val is not None and prev) else 0,
                    "today_delta": today_delta,
                    "today_high": max(series) if series else val,
                    "today_low": min(series) if series else val,
                    "today_changes": changes,
                    "avg_per_hour": round(today_delta / elapsed_h, 2),
                    "total_delta": (val - first[1]) if (val is not None and first) else 0,
                    "d24": d24,
                    "d7d": d7d,
                    "samples": samples,
                    "last_change_ts": last_change,
                },
                "goals": [],
                "health": {
                    "status": st["status"],
                    "last_error": st["last_error"],
                    "last_success_ts": st["last_success_ts"],
                    "requests": st["requests"],
                },
            }
            items.append(item)
            if uid == main_uid:
                main_follower = val

        # 排名 + 与主账号差值 + 主账号目标进度
        ranked = sorted(
            [it for it in items if it["follower"] is not None],
            key=lambda x: x["follower"],
            reverse=True,
        )
        for i, it in enumerate(ranked, 1):
            it["rank"] = i
        for it in items:
            it.setdefault("rank", None)
            it["vs_main"] = (
                (it["follower"] - main_follower)
                if (it["follower"] is not None and main_follower is not None)
                else None
            )
            if it["is_main"]:
                cur_val = it["follower"] or 0
                it["goals"] = [
                    {
                        "value": t,
                        "remain": max(0, t - cur_val),
                        "pct": round(min(100.0, cur_val / t * 100), 1) if t else 0,
                    }
                    for t in self.cfg["targets"]
                ]

        statuses = [it["health"]["status"] for it in items]
        overall = (
            "ok"
            if statuses and all(s == "ok" for s in statuses)
            else ("error" if statuses and all(s == "error" for s in statuses) else "partial")
        )
        next_poll = max(0, int(self.cycle_started + self.cfg["interval"] - now))
        return {
            "ok": True,
            "config": {
                "accounts": self.cfg["accounts"],
                "port": self.cfg["port"],
                "interval": self.cfg["interval"],
                "targets": self.cfg["targets"],
                "notify": self.cfg["notify"],
                "sound": self.cfg["sound"],
                "theme": self.cfg["theme"],
            },
            "main_uid": main_uid,
            "accounts": items,
            "health": {
                "status": overall,
                "requests": self.requests,
                "next_poll_in": next_poll,
                "server_time": int(now),
            },
        }

    @staticmethod
    def _compact(rows, limit=600):
        """压缩连续相同值，保留每个变化点（阶梯图需要）。"""
        compact = []
        for ts, val in rows:
            if compact and compact[-1][1] == val:
                compact[-1] = [ts, val]
            else:
                compact.append([ts, val])
        if len(compact) > limit:
            step = len(compact) / float(limit)
            sampled = [compact[int(i * step)] for i in range(limit)]
            sampled[-1] = compact[-1]
            compact = sampled
        return compact

    def history(self, range_key, uid=None):
        spans = {"1h": 3600, "6h": 6 * 3600, "24h": 86400, "7d": 7 * 86400, "all": 0}
        span = spans.get(range_key, 86400)
        now = time.time()
        start = now - span if span else 0
        with db() as con:
            if uid:
                rows = con.execute(
                    "SELECT ts, follower FROM account_samples "
                    "WHERE uid=? AND ts>=? ORDER BY ts",
                    (int(uid), start),
                ).fetchall()
                series = {int(uid): self._compact(rows)}
            else:
                rows = con.execute(
                    "SELECT uid, ts, follower FROM account_samples "
                    "WHERE ts>=? ORDER BY uid, ts",
                    (start,),
                ).fetchall()
                raw = {}
                for u, ts, val in rows:
                    raw.setdefault(u, []).append((ts, val))
                series = {u: self._compact(v) for u, v in raw.items()}
        return {
            "range": range_key,
            "start": int(start),
            "end": int(now),
            "series": {str(k): v for k, v in series.items()},
        }

    def events(self, limit=80):
        limit = min(max(int(limit), 1), 500)
        names = {a["uid"]: a["name"] for a in self.cfg["accounts"]}
        with db() as con:
            rows = con.execute(
                "SELECT id, uid, ts, delta, after FROM account_events "
                "ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [
            {
                "id": r[0],
                "uid": r[1],
                "name": names.get(r[1], f"UID {r[1]}"),
                "ts": r[2],
                "delta": r[3],
                "after": r[4],
            }
            for r in rows
        ]

    def export_csv(self):
        accounts = list(self.cfg["accounts"])
        with db() as con:
            rows = con.execute(
                "SELECT ts, uid, follower FROM account_samples ORDER BY ts"
            ).fetchall()
        table = {}
        for ts, uid, val in rows:
            table.setdefault(ts, {})[uid] = val
        out = io.StringIO()
        w = csv.writer(out)
        w.writerow(["时间"] + [f"{a['name']}(UID {a['uid']})" for a in accounts])
        for ts in sorted(table):
            line = [datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S")]
            for a in accounts:
                v = table[ts].get(a["uid"])
                line.append("" if v is None else v)
            w.writerow(line)
        return ("\ufeff" + out.getvalue()).encode("utf-8")

    # ---- 配置更新 ----
    def update_config(self, patch):
        allowed = {"interval", "targets", "notify", "sound", "theme", "accounts"}
        for k, v in patch.items():
            if k not in allowed:
                continue
            if k == "interval":
                self.cfg[k] = max(MIN_INTERVAL, int(v))
            elif k == "targets":
                self.cfg["targets"] = normalize_targets(v, [10000, 12000])
            elif k == "accounts":
                accounts = normalize_accounts(v, self.cfg["accounts"])
                if accounts:
                    self.cfg["accounts"] = accounts
                    self._load_last()
                    self.refresh()
            elif k in ("notify", "sound"):
                self.cfg[k] = bool(v)
            else:
                self.cfg[k] = str(v)
        save_config(self.cfg)
        return self.cfg

    def stop(self):
        self.stop_flag.set()
        self.wake.set()


# --------------------------------------------------------------------------- 服务
class App:
    def __init__(self, cfg):
        self.cfg = cfg
        self.monitor = Monitor(cfg)
        self.done = threading.Event()


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    @property
    def app(self):
        return self.server.app

    def _send(self, body, ctype="application/json; charset=utf-8", extra=None):
        if isinstance(body, (dict, list)):
            body = json.dumps(body, ensure_ascii=False).encode("utf-8")
        elif isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
        self.send_header("Access-Control-Allow-Origin", "*")
        if extra:
            for k, v in extra.items():
                self.send_header(k, v)
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_GET(self):
        parsed = urlparse(self.path)
        path, q = parsed.path, parse_qs(parsed.query)
        if path in ("/", "/index.html"):
            if not HTML_PATH.exists():
                return self._send("dashboard.html 缺失", "text/plain; charset=utf-8")
            return self._send(HTML_PATH.read_bytes(), "text/html; charset=utf-8")

        if path == "/assets/avatar.jpg":
            if AVATAR_PATH.exists():
                return self._send(AVATAR_PATH.read_bytes(), "image/jpeg")
            return self.send_error(404)
        if path.startswith("/assets/avatar_"):
            stem = path[len("/assets/avatar_"):].split(".")[0]
            try:
                f = avatar_file(int(stem))
            except ValueError:
                return self.send_error(404)
            if f.exists():
                return self._send(f.read_bytes(), "image/jpeg")
            return self.send_error(404)
        if path == "/favicon.ico":
            self.send_response(204)
            self.end_headers()
            return

        if path == "/api/state":
            return self._send(self.app.monitor.state())
        if path == "/api/history":
            uid = q.get("uid", [""])[0]
            try:
                uid = int(uid) if uid else None
            except ValueError:
                uid = None
            return self._send(
                self.app.monitor.history(q.get("range", ["24h"])[0], uid)
            )
        if path == "/api/events":
            return self._send(self.app.monitor.events(q.get("limit", ["80"])[0]))
        if path == "/api/refresh":
            self.app.monitor.refresh()
            return self._send({"ok": True})
        if path == "/api/export.csv":
            return self._send(
                self.app.monitor.export_csv(),
                "text/csv; charset=utf-8",
                {"Content-Disposition": 'attachment; filename="bilibili_fans_history.csv"'},
            )
        return self.send_error(404)

    def do_POST(self):
        parsed = urlparse(self.path)
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b"{}"
        try:
            payload = json.loads(raw.decode("utf-8"))
        except Exception:
            payload = {}
        if parsed.path == "/api/config":
            return self._send(
                {"ok": True, "config": self.app.monitor.update_config(payload)}
            )
        if parsed.path == "/api/shutdown":
            self._send({"ok": True, "message": "监控已停止"})
            threading.Thread(target=self._shutdown, daemon=True).start()
            return
        return self.send_error(404)

    def _shutdown(self):
        self.app.monitor.stop()
        self.app.server.shutdown()
        self.app.done.set()

    def log_message(self, fmt, *args):
        pass


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, addr, app):
        self.app = app
        super().__init__(addr, Handler)


# --------------------------------------------------------------------------- 头像
def fetch_card(uid):
    req = urllib.request.Request(
        CARD_API.format(uid=uid),
        headers={"User-Agent": UA, "Referer": f"https://space.bilibili.com/{uid}"},
    )
    with urllib.request.urlopen(req, timeout=10) as r:
        obj = json.loads(r.read().decode("utf-8"))
    if obj.get("code") != 0:
        raise RuntimeError(f"card 接口返回 code={obj.get('code')}")
    data = obj.get("data") or {}
    return data.get("card") or {}


def download_avatars(cfg):
    ASSET_DIR.mkdir(parents=True, exist_ok=True)
    for acc in cfg["accounts"]:
        target = avatar_file(acc["uid"])
        if target.exists() and target.stat().st_size > 100:
            continue
        try:
            card = fetch_card(acc["uid"])
            face = card.get("face")
            if not face:
                continue
            req = urllib.request.Request(
                face,
                headers={"User-Agent": UA, "Referer": "https://www.bilibili.com/"},
            )
            with urllib.request.urlopen(req, timeout=15) as r:
                target.write_bytes(r.read())
            print(f"[ok] 头像已缓存：{acc['name']}")
        except Exception as exc:
            print(f"[warn] {acc['name']} 头像下载失败（不影响监控）: {exc}")


def find_browser():
    pf = os.environ.get("PROGRAMFILES", "")
    pf86 = os.environ.get("PROGRAMFILES(X86)", "") or pf
    la = os.environ.get("LOCALAPPDATA", "")
    candidates = [
        os.path.join(pf86, "Microsoft", "Edge", "Application", "msedge.exe"),
        os.path.join(pf, "Microsoft", "Edge", "Application", "msedge.exe"),
        os.path.join(la, "Microsoft", "Edge", "Application", "msedge.exe"),
        os.path.join(pf, "Google", "Chrome", "Application", "chrome.exe"),
        os.path.join(pf86, "Google", "Chrome", "Application", "chrome.exe"),
        os.path.join(la, "Google", "Chrome", "Application", "chrome.exe"),
    ]
    for p in candidates:
        if p and os.path.isfile(p):
            return p
    for name in ("msedge", "chrome", "chromium"):
        p = shutil.which(name)
        if p:
            return p
    return None


def open_board(url, base):
    exe = find_browser()
    if not exe:
        import webbrowser

        print("[warn] 未找到 Edge/Chrome，已用默认浏览器打开")
        webbrowser.open(url)
        return None
    args = [
        exe,
        f"--app={url}",
        "--window-size=1400,940",
        "--window-position=70,50",
        f"--user-data-dir={base / 'browser-profile'}",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-background-timer-throttling",
    ]
    try:
        return subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception as exc:
        print(f"[warn] 启动独立窗口失败: {exc}")
        import webbrowser

        webbrowser.open(url)
        return None


def main():
    ap = argparse.ArgumentParser(description="B站粉丝对比监控看板")
    ap.add_argument("--daemon", action="store_true", help="仅后台采集，不打开看板窗口")
    args = ap.parse_args()

    cfg = load_config()
    save_config(cfg)
    app = App(cfg)
    app.monitor.start()

    try:
        server = Server(("127.0.0.1", int(cfg["port"])), app)
    except OSError as exc:
        print(f"[fatal] 端口 {cfg['port']} 被占用: {exc}")
        print("        修改 config.json 里的 port 后重试")
        return 1
    app.server = server
    threading.Thread(target=server.serve_forever, name="http", daemon=True).start()
    download_avatars(cfg)

    url = f"http://127.0.0.1:{cfg['port']}/"
    print("=" * 62)
    print("  B站粉丝对比监控看板  已启动")
    for i, acc in enumerate(cfg["accounts"]):
        print(f"  {'主账号' if i == 0 else '对比号'}: {acc['name']}  (UID {acc['uid']})")
    print(f"  地址  : {url}")
    print(f"  频率  : 每 {cfg['interval']} 秒采集一轮")
    print(f"  数据  : {DB_PATH}")
    print("  提示  : 关闭本窗口即可停止监控；或页面「设置 → 停止监控」")
    print("=" * 62, flush=True)

    if not args.daemon:
        open_board(url, BASE)

    try:
        while not app.done.wait(0.5):
            pass
    except KeyboardInterrupt:
        pass
    finally:
        app.monitor.stop()
        try:
            server.shutdown()
        except Exception:
            pass
    print("[bye] 监控已停止")
    return 0


if __name__ == "__main__":
    sys.exit(main())
