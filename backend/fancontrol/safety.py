"""Safety watchdog — highest priority fan decisions."""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from enum import Enum
from typing import TYPE_CHECKING

from fancontrol.config import SafetyConfig
from fancontrol.hardware.base import FanCommand, SensorSnapshot

if TYPE_CHECKING:
    from fancontrol.storage import Storage

logger = logging.getLogger(__name__)


class SafetyFlag(str, Enum):
    OK = "ok"
    AUTO_TEMP = "auto_temp"
    EMERGENCY_TEMP = "emergency_temp"
    STALE = "stale"
    IPMI_FAILURE = "ipmi_failure"
    FAN_FAILURE = "fan_failure"


@dataclass
class SafetyState:
    flags: set[SafetyFlag] = field(default_factory=lambda: {SafetyFlag.OK})
    in_idrac_auto: bool = False
    emergency_active: bool = False
    latched_auto: bool = False
    per_fan_slew: list[int] = field(default_factory=list)
    ease_from_auto_pct: int | None = None
    current_slew_pct: int = 25
    fan_fail_fans: set[int] = field(default_factory=set)
    fan_fail_since: dict[int, float] = field(default_factory=dict)
    active_trip: SafetyFlag | None = None  # for transition-only events/alerts


@dataclass
class SafetyDecision:
    """Optional override command and whether active mode should run."""

    command: FanCommand | None = None
    force_idrac_auto: bool = False
    force_emergency: bool = False
    skip_mode: bool = False
    event_message: str | None = None
    new_trip: bool = False


class SafetyMonitor:
    """Evaluates all non-negotiable rules each control tick."""

    def __init__(self, cfg: SafetyConfig, storage: Storage | None = None) -> None:
        self._cfg = cfg
        self._storage = storage
        self.state = SafetyState()

    def update_config(self, cfg: SafetyConfig) -> None:
        self._cfg = cfg

    @staticmethod
    def newest_temp_ts(snap: SensorSnapshot) -> float | None:
        times = [s.temp_ts for s in snap.sockets if s.temp_ts is not None]
        return max(times) if times else None

    def max_cpu_temp(self, snap: SensorSnapshot) -> float | None:
        temps = [s.temp_c for s in snap.sockets if s.temp_c is not None]
        if not temps:
            return None
        return max(temps)

    def temps_are_stale(self, snap: SensorSnapshot, now: float) -> bool:
        ref = self.newest_temp_ts(snap)
        if ref is None:
            return True
        return (now - ref) >= self._cfg.stale_after_s

    @staticmethod
    def fan_data_fresh(snap: SensorSnapshot, now: float, stale_after_s: float) -> bool:
        if snap.fans_ts is None:
            return False
        return (now - snap.fans_ts) < stale_after_s

    async def evaluate(
        self,
        snap: SensorSnapshot,
        *,
        ipmi_failures: int,
        commanded_pcts: list[int] | None,
        emergency_ui_active: bool,
        now: float | None = None,
    ) -> SafetyDecision:
        now = now or time.time()
        prev_trip = self.state.active_trip
        self.state.flags = {SafetyFlag.OK}
        t_max = self.max_cpu_temp(snap)
        decision = SafetyDecision()

        # Stale CPU temps — age from per-socket temp_ts, not snap.ts or cached temp_c.
        if t_max is None or self.temps_are_stale(snap, now):
            self.state.flags.add(SafetyFlag.STALE)
            return await self._trip_auto(
                decision,
                "CPU temperature data stale or missing",
                SafetyFlag.STALE,
                prev_trip,
            )

        if t_max >= self._cfg.emergency_at or emergency_ui_active:
            self.state.flags.discard(SafetyFlag.OK)
            self.state.flags.add(SafetyFlag.EMERGENCY_TEMP)
            self.state.emergency_active = True
            decision.force_emergency = True
            decision.command = FanCommand(kind="global_pct", global_pct=100)
            decision.skip_mode = True
            decision.new_trip = self._mark_trip(SafetyFlag.EMERGENCY_TEMP, prev_trip)
            return decision

        self.state.emergency_active = False

        if t_max >= self._cfg.auto_at:
            self.state.latched_auto = True
            self.state.flags.add(SafetyFlag.AUTO_TEMP)
            return await self._trip_auto(
                decision,
                f"CPU {t_max:.0f}C >= auto_at ({self._cfg.auto_at})",
                SafetyFlag.AUTO_TEMP,
                prev_trip,
            )
        if self.state.latched_auto and t_max > self._cfg.back_at:
            self.state.flags.add(SafetyFlag.AUTO_TEMP)
            return await self._trip_auto(
                decision,
                f"CPU {t_max:.0f}C still above back_at ({self._cfg.back_at})",
                SafetyFlag.AUTO_TEMP,
                prev_trip,
                same_trip_ok=True,
            )
        if self.state.latched_auto and t_max <= self._cfg.back_at:
            self.state.latched_auto = False
            self.state.in_idrac_auto = False
            self.state.ease_from_auto_pct = 35
            self.state.current_slew_pct = 35
            self._clear_trip_if(SafetyFlag.AUTO_TEMP)

        if ipmi_failures >= 3:
            self.state.flags.add(SafetyFlag.IPMI_FAILURE)
            return await self._trip_auto(
                decision,
                f"{ipmi_failures} consecutive IPMI fan command failures",
                SafetyFlag.IPMI_FAILURE,
                prev_trip,
            )

        manual_cmd = commanded_pcts is not None and any(p > 0 for p in commanded_pcts)
        if manual_cmd and not self.fan_data_fresh(snap, now, self._cfg.stale_after_s):
            self.state.flags.add(SafetyFlag.IPMI_FAILURE)
            return await self._trip_auto(
                decision,
                "Fan RPM data stale under manual control — IPMI read failure",
                SafetyFlag.IPMI_FAILURE,
                prev_trip,
            )

        ff = self._check_fan_failure(snap, commanded_pcts, now)
        if ff is not None:
            self.state.flags.add(SafetyFlag.FAN_FAILURE)
            decision.skip_mode = True
            decision.event_message = ff
            decision.command = FanCommand(
                kind="per_fan", fan_pcts=self._fan_fail_cmd(snap, commanded_pcts)
            )
            decision.new_trip = self._mark_trip(SafetyFlag.FAN_FAILURE, prev_trip)
            if decision.new_trip and self._storage:
                await self._storage.insert_event("error", "safety", ff)
            return decision

        self.state.in_idrac_auto = False
        if prev_trip is not None and self.state.active_trip == prev_trip:
            self._clear_trip_if(prev_trip)
        return decision

    def _mark_trip(self, flag: SafetyFlag, prev: SafetyFlag | None, *, same_trip_ok: bool = False) -> bool:
        if same_trip_ok and prev == flag:
            self.state.active_trip = flag
            return False
        if self.state.active_trip != flag:
            self.state.active_trip = flag
            return True
        return False

    def _clear_trip_if(self, flag: SafetyFlag) -> None:
        if self.state.active_trip == flag:
            self.state.active_trip = None

    async def _trip_auto(
        self,
        decision: SafetyDecision,
        msg: str,
        flag: SafetyFlag,
        prev_trip: SafetyFlag | None,
        *,
        same_trip_ok: bool = False,
    ) -> SafetyDecision:
        self.state.in_idrac_auto = True
        decision.force_idrac_auto = True
        decision.command = FanCommand(kind="idrac_auto")
        decision.skip_mode = True
        decision.event_message = msg
        decision.new_trip = self._mark_trip(flag, prev_trip, same_trip_ok=same_trip_ok)
        if decision.new_trip and self._storage:
            await self._storage.insert_event("warning", "safety", msg)
        return decision

    def _check_fan_failure(
        self,
        snap: SensorSnapshot,
        commanded_pcts: list[int] | None,
        now: float,
    ) -> str | None:
        if commanded_pcts is None or len(snap.fans) < len(commanded_pcts):
            return None
        if not self.fan_data_fresh(snap, now, self._cfg.stale_after_s):
            return None
        for i, cmd in enumerate(commanded_pcts):
            if cmd < 20:
                self.state.fan_fail_since.pop(i, None)
                continue
            rpm = snap.fans[i].rpm if i < len(snap.fans) else 0
            if rpm < 300:
                since = self.state.fan_fail_since.setdefault(i, now)
                if now - since >= 10.0:
                    self.state.fan_fail_fans.add(i)
                    return f"Fan {i + 1} failed: cmd {cmd}% but RPM {rpm}"
            else:
                self.state.fan_fail_since.pop(i, None)
        return None

    def _fan_fail_cmd(
        self, snap: SensorSnapshot, commanded_pcts: list[int] | None
    ) -> list[int]:
        n = len(snap.fans) if snap.fans else 6
        base = commanded_pcts or [100] * n
        out = list(base)
        for i in range(n):
            if i not in self.state.fan_fail_fans:
                out[i] = 100
        return out

    def apply_slew(self, target_pct: int) -> int:
        cur = self.state.current_slew_pct
        if self.state.ease_from_auto_pct is not None:
            cur = self.state.ease_from_auto_pct
            self.state.ease_from_auto_pct = None
            self.state.current_slew_pct = cur
        cfg = self._cfg
        if target_pct > cur:
            cur = min(target_pct, cur + cfg.up_step)
        elif target_pct < cur:
            cur = max(target_pct, cur - cfg.down_step)
        cur = max(cfg.min_pct, min(100, cur))
        self.state.current_slew_pct = cur
        return cur

    def apply_slew_list(self, targets: list[int]) -> list[int]:
        cfg = self._cfg
        if len(self.state.per_fan_slew) != len(targets):
            self.state.per_fan_slew = list(targets)
        out: list[int] = []
        cur_list = self.state.per_fan_slew
        for i, tgt in enumerate(targets):
            cur = cur_list[i] if i < len(cur_list) else tgt
            if tgt > cur:
                cur = min(tgt, cur + cfg.up_step)
            elif tgt < cur:
                cur = max(tgt, cur - cfg.down_step)
            cur = max(cfg.min_pct, min(100, cur))
            out.append(cur)
        self.state.per_fan_slew = out
        return out