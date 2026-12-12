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

    def __init__(self, path: str) -> None:
        self._path = path
        self._stopped = False
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="sqlite")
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

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self._path, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.executescript(SCHEMA)

    async def _run(self, fn, *args):
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(self._executor, fn, *args)

    async def enqueue_samples(self, rows: list[tuple[float, str, float]]) -> None:
        async with self._batch_lock:
            self._pending.extend(rows)
        if len(self._pending) >= 50:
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
        while True:
            await asyncio.sleep(1.0)
            await self.flush()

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

        series_map = await self._run(_q)
        out: list[HistorySeries] = []
        for k in keys:
            pts = series_map.get(k, [])
            out.append(HistorySeries(key=k, points=self._downsample(pts, max_points)))
        return out

    async def query_scatter(
        self, x_key: str, y_key: str, from_ts: float, to_ts: float
    ) -> list[tuple[float, float]]:
        def _q():
            with self._connect() as conn:
                cur = conn.execute(
                    """
                    SELECT x.value, y.value FROM samples x
                    INNER JOIN samples y ON x.ts = y.ts
                    WHERE x.key=? AND y.key=? AND x.ts>=? AND x.ts<=?
                    """,
                    (x_key, y_key, from_ts, to_ts),
                )
                return [(float(a), float(b)) for a, b in cur.fetchall()]

        return await self._run(_q)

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
                await self._rollup_minute()
            except Exception:
                logger.exception("minute rollup failed")
            if int(time.time()) % 3600 < 60:
                try:
                    await self._rollup_hour()
                except Exception:
                    logger.exception("hour rollup failed")

    async def _rollup_minute(self) -> None:
        now = time.time()
        bucket = int(now // 60) * 60 - 60

        def _do():
            with self._connect() as conn:
                cur = conn.execute(
                    """
                    SELECT key, avg(value), min(value), max(value)
                    FROM samples WHERE ts>=? AND ts<?
                    GROUP BY key
                    """,
                    (bucket, bucket + 60),
                )
                rows = [(bucket, k, a, mn, mx) for k, a, mn, mx in cur.fetchall()]
                if rows:
                    conn.executemany(
                        "INSERT INTO samples_1m(ts,key,avg,min,max) VALUES (?,?,?,?,?)",
                        rows,
                    )
                    conn.commit()

        await self._run(_do)

    async def _rollup_hour(self) -> None:
        now = time.time()
        bucket = int(now // 3600) * 3600 - 3600

        def _do():
            with self._connect() as conn:
                cur = conn.execute(
                    """
                    SELECT key, avg(avg), min(min), max(max)
                    FROM samples_1m WHERE ts>=? AND ts<?
                    GROUP BY key
                    """,
                    (bucket, bucket + 3600),
                )
                rows = [(bucket, k, a, mn, mx) for k, a, mn, mx in cur.fetchall()]
                if rows:
                    conn.executemany(
                        "INSERT INTO samples_1h(ts,key,avg,min,max) VALUES (?,?,?,?,?)",
                        rows,
                    )
                    conn.commit()

        await self._run(_do)

    async def _retention_loop(self) -> None:
        while True:
            await asyncio.sleep(86400)
            await self._prune()

    async def _prune(self) -> None:
        now = time.time()

        def _do():
            with self._connect() as conn:
                conn.execute("DELETE FROM samples WHERE ts < ?", (now - 7 * 86400,))
                conn.execute("DELETE FROM samples_1m WHERE ts < ?", (now - 90 * 86400,))
                conn.execute("DELETE FROM samples_1h WHERE ts < ?", (now - 730 * 86400,))
                conn.commit()

        await self._run(_do)