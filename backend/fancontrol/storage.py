"""SQLite persistence: samples, rollups, events, settings."""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any, Literal

logger = logging.getLogger(__name__)

RetentionTable = Literal["samples", "samples_1m", "samples_1h"]


SCHEMA = """
PRAGMA journal_mode=WAL;
CREATE TABLE IF NOT EXISTS samples (
    ts REAL NOT NULL,
    key TEXT NOT NULL,
    value REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_samples_key_ts ON samples(key, ts);
CREATE INDEX IF NOT EXISTS idx_samples_ts ON samples(ts);

CREATE TABLE IF NOT EXISTS samples_1m (
    ts REAL NOT NULL,
    key TEXT NOT NULL,
    avg REAL, min REAL, max REAL
);
CREATE INDEX IF NOT EXISTS idx_samples_1m_key_ts ON samples_1m(key, ts);

CREATE TABLE IF NOT EXISTS samples_1h (
    ts REAL NOT NULL,
    key TEXT NOT NULL,
    avg REAL, min REAL, max REAL
);
CREATE INDEX IF NOT EXISTS idx_samples_1h_key_ts ON samples_1h(key, ts);

CREATE TABLE IF NOT EXISTS events (
    ts REAL NOT NULL,
    level TEXT NOT NULL,
    source TEXT NOT NULL,
    message TEXT NOT NULL,
    data_json TEXT
);
CREATE INDEX IF NOT EXISTS idx_events_ts ON events(ts);

CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value_json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS models (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_ts REAL,
    kind TEXT,
    data_json TEXT,
    active INTEGER DEFAULT 0
);

CREATE TABLE IF NOT EXISTS experiments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT,
    started_ts REAL,
    ended_ts REAL,
    config_json TEXT,
    results_json TEXT
);
"""


@dataclass
class HistoryPoint:
    ts: float
    value: float


@dataclass
class HistorySeries:
    key: str
    points: list[HistoryPoint]


class Storage:
    """Async façade over sqlite3 using a thread pool."""

    # Pending rows above this are flushed early (memory guard; ~3 min at default rates).
    MAX_PENDING = 5000

    def __init__(self, path: str, *, flush_s: float = 1.0, raw_keep_days: float = 7.0) -> None:
        self._path = path
        self._flush_s = flush_s
        self._raw_keep_s = raw_keep_days * 86400
        self._stopped = False
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="sqlite")
        # Long analytic reads (history, scatter, model fitting) get their own thread, so
        # event writes awaited from the control loop never queue behind them (WAL allows
        # one writer alongside readers).
        self._read_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="sqlite-read")
        self._pending: list[tuple[float, str, float]] = []
        self._batch_lock = asyncio.Lock()
        self._bg_tasks: list[asyncio.Task[None]] = []

    async def start(self) -> None:
        await self._run(self._init_db)
        self._bg_tasks = [
            asyncio.create_task(self._flush_loop(), name="storage-flush"),
            asyncio.create_task(self._rollup_loop(), name="storage-rollup"),
            asyncio.create_task(self._retention_loop(), name="storage-retention"),
        ]

    async def stop(self) -> None:
        if getattr(self, "_stopped", False):
            return
        self._stopped = True
        for t in self._bg_tasks:
            t.cancel()
        await asyncio.gather(*self._bg_tasks, return_exceptions=True)
        await self.flush()
        self._executor.shutdown(wait=True)
        self._read_executor.shutdown(wait=True)

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self._path, check_same_thread=False, timeout=10)
        conn.row_factory = sqlite3.Row
        # WAL + NORMAL: durable enough for telemetry, far fewer fsyncs on the host disk.
        conn.execute("PRAGMA synchronous=NORMAL")
        return conn

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.executescript(SCHEMA)

    async def _run(self, fn, *args):
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(self._executor, fn, *args)

    async def _run_read(self, fn, *args):
        """Read-only work that may take seconds (see _read_executor)."""
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(self._read_executor, fn, *args)

    async def enqueue_samples(self, rows: list[tuple[float, str, float]]) -> None:
        async with self._batch_lock:
            self._pending.extend(rows)
        if len(self._pending) >= self.MAX_PENDING:
            await self.flush()

    async def flush(self) -> None:
        async with self._batch_lock:
            batch = self._pending
            self._pending = []
        if not batch:
            return

        def _insert():
            with self._connect() as conn:
                conn.executemany("INSERT INTO samples(ts,key,value) VALUES (?,?,?)", batch)
                conn.commit()

        await self._run(_insert)

    async def _flush_loop(self) -> None:
        # One commit per flush_s instead of per tick: far fewer disk writes. Readers
        # of raw samples call flush() first, so queries always include pending rows.
        while True:
            await asyncio.sleep(self._flush_s)
            try:
                await self.flush()
            except Exception:
                # Telemetry loss is acceptable; a dead flush loop (memory growth) is not.
                logger.exception("sample flush failed; batch dropped")

    async def insert_event(
        self, level: str, source: str, message: str, data: dict[str, Any] | None = None
    ) -> None:
        ts = time.time()
        data_json = json.dumps(data) if data else None

        def _ins():
            with self._connect() as conn:
                conn.execute(
                    "INSERT INTO events(ts,level,source,message,data_json) VALUES (?,?,?,?,?)",
                    (ts, level, source, message, data_json),
                )
                conn.commit()

        await self._run(_ins)

    async def get_events(self, level: str | None = None, limit: int = 100) -> list[dict]:
        def _q():
            with self._connect() as conn:
                if level:
                    cur = conn.execute(
                        "SELECT * FROM events WHERE level=? ORDER BY ts DESC LIMIT ?",
                        (level, limit),
                    )
                else:
                    cur = conn.execute(
                        "SELECT * FROM events ORDER BY ts DESC LIMIT ?", (limit,)
                    )
                return [dict(r) for r in cur.fetchall()]

        return await self._run(_q)

    async def get_setting(self, key: str) -> Any | None:
        def _q():
            with self._connect() as conn:
                row = conn.execute(
                    "SELECT value_json FROM settings WHERE key=?", (key,)
                ).fetchone()
            return json.loads(row["value_json"]) if row else None

        return await self._run(_q)

    async def put_setting(self, key: str, value: Any) -> None:
        def _ins():
            with self._connect() as conn:
                conn.execute(
                    "INSERT OR REPLACE INTO settings(key,value_json) VALUES (?,?)",
                    (key, json.dumps(value)),
                )
                conn.commit()

        await self._run(_ins)

    async def get_all_settings(self) -> dict[str, Any]:
        def _q():
            with self._connect() as conn:
                rows = conn.execute("SELECT key,value_json FROM settings").fetchall()
            return {r["key"]: json.loads(r["value_json"]) for r in rows}

        return await self._run(_q)

    # ---------------------------------------------------------------- models
    async def save_model(self, kind: str, data: dict[str, Any], activate: bool) -> int:
        def _ins() -> int:
            with self._connect() as conn:
                if activate:
                    conn.execute("UPDATE models SET active=0")
                cur = conn.execute(
                    "INSERT INTO models(created_ts,kind,data_json,active) VALUES (?,?,?,?)",
                    (time.time(), kind, json.dumps(data), 1 if activate else 0),
                )
                conn.commit()
                return int(cur.lastrowid)

        return await self._run(_ins)

    async def activate_model(self, model_id: int) -> bool:
        def _upd() -> bool:
            with self._connect() as conn:
                if not conn.execute("SELECT 1 FROM models WHERE id=?", (model_id,)).fetchone():
                    return False
                conn.execute("UPDATE models SET active = (id = ?)", (model_id,))
                conn.commit()
                return True

        return await self._run(_upd)

    async def get_model(self, model_id: int | None = None) -> dict[str, Any] | None:
        """A model row by id, or the active step-test ("thermal") one when id is None."""
        def _q():
            with self._connect() as conn:
                if model_id is None:
                    row = conn.execute("SELECT * FROM models WHERE active=1 AND kind='thermal' "
                                       "ORDER BY id DESC LIMIT 1").fetchone()
                else:
                    row = conn.execute("SELECT * FROM models WHERE id=?", (model_id,)).fetchone()
            if not row:
                return None
            return {"id": row["id"], "created_ts": row["created_ts"], "kind": row["kind"],
                    "active": bool(row["active"]), "data": json.loads(row["data_json"])}

        return await self._run(_q)

    async def save_contrib_model(self, data: dict[str, Any], keep: int = 20) -> int:
        """Store a refitted contribution model; keep only the newest `keep` of them.
        Contribution models never touch the `active` flag of step-test models."""
        def _ins() -> int:
            with self._connect() as conn:
                cur = conn.execute("INSERT INTO models(created_ts,kind,data_json,active) VALUES (?,?,?,0)",
                                   (time.time(), "contrib", json.dumps(data)))
                conn.execute("DELETE FROM models WHERE kind='contrib' AND id NOT IN "
                             "(SELECT id FROM models WHERE kind='contrib' ORDER BY id DESC LIMIT ?)", (keep,))
                conn.commit()
                return int(cur.lastrowid)

        return await self._run(_ins)

    async def latest_model(self, kind: str) -> dict[str, Any] | None:
        def _q():
            with self._connect() as conn:
                row = conn.execute("SELECT * FROM models WHERE kind=? ORDER BY id DESC LIMIT 1", (kind,)).fetchone()
            if not row:
                return None
            return {"id": row["id"], "created_ts": row["created_ts"], "kind": row["kind"],
                    "data": json.loads(row["data_json"])}

        return await self._run(_q)

    async def aligned_rows(self, keys: list[str], from_ts: float, to_ts: float) -> dict[str, Any]:
        """Raw samples pivoted to one row per sample time: {"ts": [...], key: [...]}.
        Missing values are NaN. Includes rows not yet flushed."""
        await self.flush()

        def _q():
            import numpy as np
            # One indexed (key, ts) range scan per key, aligned on the union of sample
            # times. Per key only ~60 k rows (7 days) are in Python at a time, not the
            # ~1.6 M rows of all keys (~200 MB as tuples).
            per_key: dict[str, np.ndarray] = {}
            with self._connect() as conn:
                conn.row_factory = None
                for k in keys:
                    rows = conn.execute("SELECT ts, value FROM samples WHERE key=? AND ts>=? AND ts<=? ORDER BY ts",
                                        (k, from_ts, to_ts)).fetchall()
                    per_key[k] = np.array(rows, dtype=float).reshape(-1, 2)
            ts_all = np.unique(np.concatenate([a[:, 0] for a in per_key.values()])) if per_key else np.empty(0)
            res: dict[str, Any] = {"ts": ts_all}
            for k, a in per_key.items():
                col = np.full(len(ts_all), np.nan)
                if len(a):
                    col[np.searchsorted(ts_all, a[:, 0])] = a[:, 1]
                res[k] = col
            return res

        return await self._run_read(_q)

    async def list_models(self) -> list[dict[str, Any]]:
        """Step-test models (contribution models are refitted continuously, see latest_model)."""
        def _q():
            with self._connect() as conn:
                rows = conn.execute("SELECT id,created_ts,kind,active,data_json FROM models "
                                    "WHERE kind='thermal' ORDER BY id DESC").fetchall()
            out = []
            for r in rows:
                d = json.loads(r["data_json"])
                out.append({"id": r["id"], "created_ts": r["created_ts"], "kind": r["kind"],
                            "active": bool(r["active"]), "G": d.get("G"), "quality": d.get("quality")})
            return out

        return await self._run(_q)

    # ----------------------------------------------------------- experiments
    async def create_experiment(self, name: str, config: dict[str, Any]) -> int:
        def _ins() -> int:
            with self._connect() as conn:
                cur = conn.execute(
                    "INSERT INTO experiments(name,started_ts,config_json,results_json) VALUES (?,?,?,?)",
                    (name, time.time(), json.dumps(config), json.dumps({"arms": [], "status": "running"})),
                )
                conn.commit()
                return int(cur.lastrowid)

        return await self._run(_ins)

    async def update_experiment(self, exp_id: int, results: dict[str, Any], ended: bool) -> None:
        def _upd():
            with self._connect() as conn:
                conn.execute(
                    "UPDATE experiments SET results_json=?, ended_ts=? WHERE id=?",
                    (json.dumps(results), time.time() if ended else None, exp_id),
                )
                conn.commit()

        await self._run(_upd)

    async def get_experiment(self, exp_id: int) -> dict[str, Any] | None:
        def _q():
            with self._connect() as conn:
                r = conn.execute("SELECT * FROM experiments WHERE id=?", (exp_id,)).fetchone()
            if not r:
                return None
            return {"id": r["id"], "name": r["name"], "started_ts": r["started_ts"], "ended_ts": r["ended_ts"],
                    "config": json.loads(r["config_json"]), "results": json.loads(r["results_json"] or "{}")}

        return await self._run(_q)

    async def list_experiments(self) -> list[dict[str, Any]]:
        def _q():
            with self._connect() as conn:
                rows = conn.execute("SELECT id FROM experiments ORDER BY id DESC LIMIT 100").fetchall()
            return [r["id"] for r in rows]

        ids = await self._run(_q)
        return [e for e in [await self.get_experiment(i) for i in ids] if e]

    async def window_values(self, keys: list[str], from_ts: float, to_ts: float) -> dict[str, list[float]]:
        """Raw values per key in [from_ts, to_ts], for experiment statistics."""
        def _q():
            out: dict[str, list[float]] = {k: [] for k in keys}
            with self._connect() as conn:
                for k in keys:
                    out[k] = [r[0] for r in conn.execute(
                        "SELECT value FROM samples WHERE key=? AND ts>=? AND ts<=?", (k, from_ts, to_ts))]
            return out

        await self.flush()
        return await self._run_read(_q)

    def _pick_table(self, from_ts: float, to_ts: float, res: str) -> str:
        span = to_ts - from_ts
        if res == "raw":
            return "samples"
        if res == "1m":
            return "samples_1m"
        if res == "1h":
            return "samples_1h"
        # auto
        if span <= 2 * 3600:
            return "samples"
        if span <= 3 * 86400:
            return "samples_1m"
        return "samples_1h"

    async def query_history(
        self,
        keys: list[str],
        from_ts: float | None = None,
        to_ts: float | None = None,
        res: str = "auto",
        max_points: int = 2000,
    ) -> list[HistorySeries]:
        to_ts = to_ts or time.time()
        from_ts = from_ts or (to_ts - 3600)
        table = self._pick_table(from_ts, to_ts, res)

        def _q():
            series: dict[str, list[HistoryPoint]] = {k: [] for k in keys}
            with self._connect() as conn:
                for key in keys:
                    if table == "samples":
                        cur = conn.execute(
                            "SELECT ts, value FROM samples WHERE key=? AND ts>=? AND ts<=? ORDER BY ts",
                            (key, from_ts, to_ts),
                        )
                        for ts, val in cur.fetchall():
                            series[key].append(HistoryPoint(ts=ts, value=val))
                    else:
                        cur = conn.execute(
                            f"SELECT ts, avg FROM {table} WHERE key=? AND ts>=? AND ts<=? ORDER BY ts",
                            (key, from_ts, to_ts),
                        )
                        for ts, val in cur.fetchall():
                            if val is not None:
                                series[key].append(HistoryPoint(ts=ts, value=val))
            return series

        if table == "samples":
            await self.flush()
        series_map = await self._run_read(_q)
        out: list[HistorySeries] = []
        for k in keys:
            pts = series_map.get(k, [])
            out.append(HistorySeries(key=k, points=self._downsample(pts, max_points)))
        return out

    async def query_scatter(
        self, keys: list[str], from_ts: float, to_ts: float, max_points: int = 3000
    ) -> list[list[float]]:
        """Rows of [v(keys[0]), v(keys[1]), ...] for control ticks where all keys exist.

        The engine writes every key of one tick with the same timestamp, so an
        exact-ts self-join pairs values without interpolation.
        """
        def _q():
            joins = " ".join(
                f"INNER JOIN samples s{i} ON s{i}.ts = s0.ts AND s{i}.key = ?" for i in range(1, len(keys))
            )
            cols = ", ".join(f"s{i}.value" for i in range(len(keys)))
            sql = (
                f"SELECT {cols} FROM samples s0 {joins} "
                "WHERE s0.key = ? AND s0.ts >= ? AND s0.ts <= ? ORDER BY s0.ts"
            )
            params = [*keys[1:], keys[0], from_ts, to_ts]
            with self._connect() as conn:
                return [list(map(float, r)) for r in conn.execute(sql, params).fetchall()]

        await self.flush()
        rows = await self._run_read(_q)
        if len(rows) > max_points:
            step = len(rows) / max_points
            rows = [rows[int(i * step)] for i in range(max_points)]
        return rows

    @staticmethod
    def _downsample(points: list[HistoryPoint], max_points: int) -> list[HistoryPoint]:
        if len(points) <= max_points:
            return points
        step = len(points) / max_points
        out: list[HistoryPoint] = []
        i = 0.0
        while int(i) < len(points) and len(out) < max_points:
            out.append(points[int(i)])
            i += step
        return out

    async def _rollup_loop(self) -> None:
        while True:
            await asyncio.sleep(60)
            try:
                await self.rollup(time.time())
            except Exception:
                logger.exception("rollup failed")

    async def rollup(self, now: float) -> None:
        """Aggregate every *complete* bucket not yet rolled up.

        Progress is derived from the newest row already in the target table, so
        sleep drift, restarts or downtime never skip or double-count a bucket.
        """
        await self._run(self._rollup_table, "samples", "samples_1m", 60, now,
                        "avg(value), min(value), max(value)")
        await self._run(self._rollup_table, "samples_1m", "samples_1h", 3600, now,
                        "avg(avg), min(min), max(max)")

    def _rollup_table(self, src: str, dst: str, size: int, now: float, aggs: str) -> None:
        end = int(now // size) * size  # start of the current, still-open bucket
        with self._connect() as conn:
            last = conn.execute(f"SELECT max(ts) FROM {dst}").fetchone()[0]
            if last is not None:
                start = int(last) + size
            else:
                first = conn.execute(f"SELECT min(ts) FROM {src}").fetchone()[0]
                if first is None:
                    return
                start = int(first // size) * size
            if start >= end:
                return
            conn.execute(
                f"""
                INSERT INTO {dst}(ts, key, avg, min, max)
                SELECT CAST(ts / ? AS INTEGER) * ?, key, {aggs}
                FROM {src} WHERE ts >= ? AND ts < ?
                GROUP BY CAST(ts / ? AS INTEGER), key
                """,
                (size, size, start, end, size),
            )
            conn.commit()

    async def _retention_loop(self) -> None:
        while True:
            try:
                await self._prune()
            except Exception:
                logger.exception("retention prune failed")
            await asyncio.sleep(6 * 3600)

    async def _prune(self) -> None:
        now = time.time()

        def _do():
            with self._connect() as conn:
                conn.execute("DELETE FROM samples WHERE ts < ?", (now - self._raw_keep_s,))
                conn.execute("DELETE FROM samples_1m WHERE ts < ?", (now - 90 * 86400,))
                conn.execute("DELETE FROM samples_1h WHERE ts < ?", (now - 730 * 86400,))
                conn.commit()

        await self._run(_do)