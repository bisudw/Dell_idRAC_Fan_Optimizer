"""Background sampling loops merging fast and slow hardware reads."""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field

from fancontrol.config import IntervalsConfig
from fancontrol.hardware.base import FanReading, HardwareBackend, SensorSnapshot, SocketReading

logger = logging.getLogger(__name__)


@dataclass
class CollectorState:
    """Thread-safe merged snapshot for engine and WebSocket."""

    latest: SensorSnapshot = field(default_factory=lambda: SensorSnapshot(ts=time.time()))
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


class Collector:
    """Runs fast (1s) and slow (config) loops, merges into latest snapshot."""

    def __init__(self, hw: HardwareBackend, intervals: IntervalsConfig) -> None:
        self._hw = hw
        self._intervals = intervals
        self.state = CollectorState()
        self._tasks: list[asyncio.Task[None]] = []
        self._stop = asyncio.Event()

    async def start(self) -> None:
        self._stop.clear()
        self._tasks = [
            asyncio.create_task(self._fast_loop(), name="collector-fast"),
            asyncio.create_task(self._slow_loop(), name="collector-slow"),
        ]

    async def stop(self) -> None:
        self._stop.set()
        for t in self._tasks:
            t.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()

    async def _fast_loop(self) -> None:
        while not self._stop.is_set():
            try:
                partial = await self._hw.read_fast()
                async with self.state.lock:
                    snap = self.state.latest
                    if partial.sockets:
                        self._merge_sockets(snap, partial.sockets)
                    # Do not bump snap.ts here — safety uses per-field temp_ts, not loop time.
            except Exception:
                logger.exception("fast read failed")
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=self._intervals.fast_s)
            except TimeoutError:
                pass

    async def _slow_loop(self) -> None:
        while not self._stop.is_set():
            try:
                partial = await self._hw.read_slow()
                async with self.state.lock:
                    snap = self.state.latest
                    if partial.sockets:
                        self._merge_sockets(snap, partial.sockets)
                    if partial.inlet_temp is not None:
                        snap.inlet_temp = partial.inlet_temp
                        snap.inlet_ts = partial.inlet_ts or partial.ts
                    if partial.exhaust_temp is not None:
                        snap.exhaust_temp = partial.exhaust_temp
                        snap.exhaust_ts = partial.exhaust_ts or partial.ts
                    if partial.fans is not None:
                        snap.fans = partial.fans
                        snap.fans_ts = partial.fans_ts or partial.ts
                    if partial.power_w is not None:
                        snap.power_w = partial.power_w
                        snap.power_ts = partial.power_ts or partial.ts
                    snap.ts = partial.ts
                    while len(snap.fans) < self._hw.fan_count:
                        snap.fans.append(FanReading())
            except Exception:
                logger.exception("slow read failed")
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=self._intervals.slow_s)
            except TimeoutError:
                pass

    @staticmethod
    def _merge_sockets(snap: SensorSnapshot, sockets: list[SocketReading]) -> None:
        """Merge socket fields; failed temp reads clear temp_c but keep temp_ts for stale age."""
        by_sock = {s.socket: s for s in sockets}
        if not snap.sockets:
            snap.sockets = [SocketReading(socket=s.socket) for s in sockets]
        for s in snap.sockets:
            upd = by_sock.get(s.socket)
            if upd is None:
                continue
            if upd.temp_c is not None:
                s.temp_c = upd.temp_c
                s.temp_ts = upd.temp_ts
            else:
                # Fresh read failed — do not keep a frozen temperature value.
                s.temp_c = None
            if upd.core_max_c is not None:
                s.core_max_c = upd.core_max_c
            if upd.load_pct is not None:
                s.load_pct = upd.load_pct