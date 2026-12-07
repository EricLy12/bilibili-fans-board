#!/usr/bin/env python3
"""把本地导出的历史样本导入云主机的 SQLite。"""
import json, sqlite3, pathlib

BASE = pathlib.Path(__file__).resolve().parent
DB = BASE / "data" / "fans.db"
SRC = BASE / "history.json"
DB.parent.mkdir(parents=True, exist_ok=True)

con = sqlite3.connect(DB, timeout=15)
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
con.execute("CREATE INDEX IF NOT EXISTS idx_samples_uid_ts ON account_samples(uid, ts)")
con.execute("CREATE INDEX IF NOT EXISTS idx_events_uid_ts ON account_events(uid, ts)")

data = json.loads(SRC.read_text(encoding="utf-8"))
rows = [(int(u), int(ts), int(f), int(fo)) for u, ts, f, fo in data["samples"]]
con.executemany(
    "INSERT OR IGNORE INTO account_samples(uid, ts, follower, following) VALUES(?,?,?,?)", rows
)
evs = [(int(u), int(ts), int(d), int(a)) for u, ts, d, a in data["events"]]
con.executemany(
    "INSERT OR IGNORE INTO account_events(uid, ts, delta, after) VALUES(?,?,?,?)", evs
)
con.commit()
n = con.execute("SELECT COUNT(*) FROM account_samples").fetchone()[0]
e = con.execute("SELECT COUNT(*) FROM account_events").fetchone()[0]
per = con.execute(
    "SELECT uid, COUNT(*), MIN(ts), MAX(ts) FROM account_samples GROUP BY uid"
).fetchall()
con.close()
print("samples", n, "events", e)
for p in per:
    print(p)
