"""Single-writer SQLite ledger. Deduplication precedes all metric updates."""

import json
import sqlite3
from threading import RLock
import time

from .offline import KEYS, summarize_offline, validate_pair
from .report import evaluate
from .schema import KEY, LABELS, validate


class Conflict(Exception):
    """The caller attempted to change an existing measurement or scoring rule."""


def encode(obj):
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), allow_nan=False)


class Store:
    def __init__(self, db, cfg):
        self.conn = sqlite3.connect(db, check_same_thread=False)
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=NORMAL")
        self.conn.executescript("""
        CREATE TABLE IF NOT EXISTS experiments (name TEXT PRIMARY KEY, cfg TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS series (key TEXT PRIMARY KEY);
        CREATE TABLE IF NOT EXISTS cases (
            experiment TEXT, workload TEXT, qps REAL,
            PRIMARY KEY (experiment, workload, qps));
        CREATE TABLE IF NOT EXISTS native (
            id TEXT PRIMARY KEY, experiment TEXT, body TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS events (
            id TEXT PRIMARY KEY, source TEXT, experiment TEXT, workload TEXT,
            qps REAL, received INTEGER, body TEXT NOT NULL);
        CREATE INDEX IF NOT EXISTS case_events ON events(source, experiment, workload, qps);
        CREATE INDEX IF NOT EXISTS expiry ON events(source, received);
        """)
        self.cfg = {k: v for k, v in cfg.items() if k != "limits"}
        if not self.cfg.get("plan"):
            self.cfg.pop("plan", None)  # Keep previous unplanned experiment snapshots compatible.
        self.limits = cfg["limits"]
        self._lock = RLock()
        self._cache_lock = RLock()
        self._cache = {}
        self._offline_cache = {}
        self._offline_version = 0
        self._versions = {}
        self._vacuum_at = 0

    def insert(self, batch):
        events = [validate(e) for e in batch]
        inserted, touched = [], set()
        now = int(time.time())
        with self._lock:
            with self.conn as conn:
                for exp in {e["experiment"] for e in events}:
                    stored = conn.execute("SELECT cfg FROM experiments WHERE name=?", (exp,)).fetchone()
                    if stored and json.loads(stored[0]) != self.cfg:
                        raise Conflict("scoring policy changed, use a new experiment")
                    conn.execute("INSERT OR IGNORE INTO experiments VALUES (?,?)", (exp, encode(self.cfg)))
                # Reserve even the unsubmitted buckets so early stopping cannot hide them.
                if self.cfg.get("plan"):
                    conn.executemany(
                        "INSERT OR IGNORE INTO cases VALUES (?,?,?)",
                        (
                            (name, item["workload"], item["qps"])
                            for name in {e["experiment"] for e in events if e["source"] == "dataset"}
                            for item in self.cfg["plan"]
                        ),
                    )
                for e in events:
                    eid = encode([e[k] for k in KEY])
                    body = encode(e)
                    case = e["experiment"], e["workload"], e["qps"]
                    cursor = conn.execute(
                        "INSERT OR IGNORE INTO events VALUES (?,?,?,?,?,?,?)",
                        (eid, e["source"], *case, now, body),
                    )
                    if cursor.rowcount == 0:
                        if conn.execute("SELECT body FROM events WHERE id=?", (eid,)).fetchone()[0] != body:
                            raise Conflict("different data for an existing request; choose a new run")
                        continue
                    inserted.append(e)
                    series = encode([e[k] for k in LABELS])
                    conn.execute("INSERT OR IGNORE INTO series VALUES (?)", (series,))
                    if e["source"] == "dataset":
                        conn.execute("INSERT OR IGNORE INTO cases VALUES (?,?,?)", case)
                        touched.add(case)
                for table in ("series", "cases"):
                    if (
                        conn.execute("SELECT count(*) FROM " + table).fetchone()[0]
                        > self.limits["max_" + table]
                    ):
                        raise Conflict("configured cardinality limit exceeded: " + table)
                if now >= self._vacuum_at:
                    conn.execute(
                        "DELETE FROM events WHERE source='online' AND received<?",
                        (now - 3600 * self.limits["online_retention_hours"],),
                    )
                    self._vacuum_at = now + 600
            for case in touched:
                self._versions[case] = self._versions.get(case, 0) + 1
        return inserted

    def add_offline(self, pair):
        validate_pair(pair)
        exp = pair["experiment"]
        rowid = encode([pair[k] for k in KEYS])
        with self._lock, self.conn as conn:
            stored = conn.execute("SELECT cfg FROM experiments WHERE name=?", (exp,)).fetchone()
            if stored and json.loads(stored[0]) != self.cfg:
                raise Conflict("scoring policy changed, use a new experiment")
            conn.execute("INSERT OR IGNORE INTO experiments VALUES (?,?)", (exp, encode(self.cfg)))
            cur = conn.execute("INSERT OR IGNORE INTO native VALUES (?,?,?)", (rowid, exp, encode(pair)))
            if not cur.rowcount:
                if conn.execute("SELECT body FROM native WHERE id=?", (rowid,)).fetchone()[0] != encode(pair):
                    raise Conflict("different data for existing offline run")
                return False
            key = encode(["offline", exp, pair["workload"], pair["engine"]])
            conn.execute("INSERT OR IGNORE INTO series VALUES (?)", (key,))
            if conn.execute("SELECT count(*) FROM series").fetchone()[0] > self.limits["max_series"]:
                raise Conflict("configured series limit exceeded")
            self._offline_version += 1
        return True

    def report(self, experiment=None):
        with self._cache_lock:
            with self._lock:
                groups = list(self.conn.execute("SELECT * FROM cases ORDER BY experiment,workload,qps"))
                configs = dict(self.conn.execute("SELECT name,cfg FROM experiments"))
                native_version = self._offline_version
                if self._offline_cache.get("version") != native_version:
                    native = [
                        json.loads(b) for (b,) in self.conn.execute("SELECT body FROM native ORDER BY id")
                    ]
            if self._offline_cache.get("version") != native_version:
                cfg = {e: json.loads(raw) for e, raw in configs.items()}
                self._offline_cache = {
                    "version": native_version,
                    "data": list(summarize_offline(native, cfg)),
                }
            offline = [
                item
                for item in self._offline_cache["data"]
                if not experiment or item["experiment"] == experiment
            ]
            result = []
            for case in groups:
                name = case[0]
                if experiment and name != experiment:
                    continue
                version, value = self._cache.get(case, (-1, None))
                with self._lock:
                    current = self._versions.get(case, 0)
                    if version != current:
                        batch = self.conn.execute(
                            "SELECT body FROM events WHERE source='dataset' AND experiment=? AND workload=? AND qps=?",
                            case,
                        ).fetchall()
                if version != current:
                    value = evaluate([json.loads(r[0]) for r in batch], json.loads(configs[name]), case)
                    self._cache[case] = current, value
                result.append(value)
            rules = {
                name: json.loads(configs[name])
                for name in sorted({item["experiment"] for item in result + offline})
            }
            return {"cases": result, "offline": offline, "config": rules}

    def close(self):
        with self._lock:
            self.conn.close()
