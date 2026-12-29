"""SQLite storage. Order intents are committed before any network call is made."""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS kv(k TEXT PRIMARY KEY, v TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS orders(client_id TEXT PRIMARY KEY, mode TEXT, order_id TEXT, product TEXT, kind TEXT,
  status TEXT, detail TEXT, created REAL, updated REAL);
CREATE TABLE IF NOT EXISTS trades(id INTEGER PRIMARY KEY, mode TEXT, strategy TEXT, product TEXT, opened REAL, closed REAL,
  qty REAL, entry REAL, exit REAL, fees REAL, pnl_usdc REAL, pnl_cad REAL, r REAL, reason TEXT, context TEXT, review TEXT);
CREATE TABLE IF NOT EXISTS decisions(id INTEGER PRIMARY KEY, ts REAL, mode TEXT, product TEXT, action TEXT, detail TEXT);
CREATE TABLE IF NOT EXISTS equity(ts REAL, mode TEXT, equity_cad REAL, realized_cad REAL, unrealized_cad REAL);
CREATE INDEX IF NOT EXISTS equity_ts ON equity(mode, ts);
CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY, ts REAL, level TEXT, kind TEXT, message TEXT);
CREATE TABLE IF NOT EXISTS strategies(version TEXT PRIMARY KEY, params TEXT, status TEXT, report TEXT, created REAL);
"""


class DB:
    def __init__(self, path: Path | str):
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.c = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self.c.row_factory = sqlite3.Row
        self.lock = threading.RLock()
        self.c.execute("PRAGMA journal_mode=WAL")
        self.c.execute("PRAGMA synchronous=FULL")
        self.c.executescript(SCHEMA)

    def x(self, sql: str, *a) -> list[dict]:
        with self.lock:
            return [dict(r) for r in self.c.execute(sql, a).fetchall()]

    def get(self, k: str, default=None):
        r = self.x("SELECT v FROM kv WHERE k=?", k)
        return json.loads(r[0]["v"]) if r else default

    def put(self, k: str, v) -> None:
        self.x("INSERT INTO kv VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", k, json.dumps(v))

    def event(self, level: str, kind: str, message: str) -> None:
        self.x("INSERT INTO events(ts,level,kind,message) VALUES(?,?,?,?)", time.time(), level, kind, message[:500])

    def save_order(self, client_id, mode, product, kind, status, order_id="", detail=None) -> None:
        now = time.time()
        self.x("""INSERT INTO orders VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(client_id) DO UPDATE SET
                  order_id=excluded.order_id,status=excluded.status,detail=excluded.detail,updated=excluded.updated""",
               client_id, mode, order_id, product, kind, status, json.dumps(detail or {}), now, now)
