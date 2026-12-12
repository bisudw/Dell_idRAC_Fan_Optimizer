"""Safety watchdog: highest-priority fan decisions, evaluated every control tick.

Rule priority (first match wins):
  1. CPU temperature stale/missing            -> iDRAC auto
  2. CPU >= emergency_at, or UI emergency     -> all fans 100 %
  3. CPU >= auto_at (latched until <= back_at) -> iDRAC auto  (same as fan-control.sh)
  4. IPMI fan-command failures (latched for ipmi_retry_s) -> iDRAC auto
  5. Fan RPM data stale while we hold manual control      -> iDRAC auto
  6. A fan commanded >= 20 % reports < 300 RPM for 10 s  -> 100 % on remaining fans
Otherwise the active mode decides, and `SlewLimiter` shapes its output.

iDRAC auto is the universal safe state: the BMC runs its own thermal loop and needs
no help from this process, so every failure we cannot reason about falls back to it.
"""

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

# Fan failure heuristics (R720 fans spin > 2000 RPM even at the 10 % floor).
FAN_FAIL_MIN_CMD_PCT = 20
FAN_FAIL_MAX_RPM = 300
FAN_FAIL_HOLD_S = 10.0
IPMI_FAIL_THRESHOLD = 3
# Speed applied when leaving iDRAC auto: fan-control.sh sets CUR=35 so the
# hand-over from iDRAC (usually running fans fast) is a gentle ramp, not a drop.
EASE_FROM_AUTO_PCT = 35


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
    latched_auto: bool = False
    ipmi_trip_until: float = 0.0
    fan_fail_fans: set[int] = field(default_factory=set)
    fan_fail_since: dict[int, float] = field(default_factory=dict)
    active_trip: SafetyFlag | None = None  # for transition-only events/alerts
    last_trip_message: str | None = None


@dataclass
class SafetyDecision:
    """Override command; when `skip_mode` is set the active mode is not consulted."""

    command: FanCommand | None = None
    force_idrac_auto: bool = False
    force_emergency: bool = False
    skip_mode: bool = False
    event_message: str | None = None
    new_trip: bool = False
    cleared_trip: SafetyFlag | None = None


class SafetyMonitor:
    """Evaluates all non-negotiable rules each control tick."""

    def __init__(self, cfg: SafetyConfig, storage: Storage | None = None) -> None:
        self._cfg = cfg
        self._storage = storage
        self.state = SafetyState()

    @property
    def cfg(self) -> SafetyConfig:
        return self._cfg

    def update_config(self, cfg: SafetyConfig) -> None:
        self._cfg = cfg

    # ----------------------------------------------------------------- helpers
    @staticmethod
    def newest_temp_ts(snap: SensorSnapshot) -> float | None:
        times = [s.temp_ts for s in snap.sockets if s.temp_ts is not None]
        return max(times) if times else None

    @staticmethod
    def max_cpu_temp(snap: SensorSnapshot) -> float | None:
        temps = [s.temp_c for s in snap.sockets if s.temp_c is not None]
        return max(temps) if temps else None

    def temps_are_stale(self, snap: SensorSnapshot, now: float) -> bool:
        ref = self.newest_temp_ts(snap)
        return ref is None or (now - ref) >= self._cfg.stale_after_s

    def fan_data_fresh(self, snap: SensorSnapshot, now: float) -> bool:
        return snap.fans_ts is not None and (now - snap.fans_ts) < self._cfg.fan_stale_after_s

    def _set_flag(self, flag: SafetyFlag) -> None:
        # OK must never coexist with a fault flag, or consumers testing
        # `OK in flags` (metrics, UI) would hide an active trip.
        self.state.flags.discard(SafetyFlag.OK)
        self.state.flags.add(flag)

    # ---------------------------------------------------------------- evaluate
    async def evaluate(
        self,
        snap: SensorSnapshot,
        *,
        ipmi_failures: int,
        commanded_pcts: list[int] | None,
        emergency_ui_active: bool,
        now: float | None = None,
    ) -> SafetyDecision:
        """Return the safety decision for this tick. `commanded_pcts` is None while
        fans are under iDRAC control (we hold no manual setting)."""
        now = time.time() if now is None else now
        self.state.flags = {SafetyFlag.OK}
        t_max = self.max_cpu_temp(snap)
        decision = SafetyDecision()

        # 1. Without a fresh CPU temperature we cannot control anything safely.
        if t_max is None or self.temps_are_stale(snap, now):
            return await self._trip_auto(decision, SafetyFlag.STALE, "CPU temperature data stale or missing")

        # 2. Emergency (temperature or operator button): maximum airflow.
        if t_max >= self._cfg.emergency_at or emergency_ui_active:
            msg = (
                f"CPU {t_max:.0f}C >= emergency_at ({self._cfg.emergency_at:.0f}) -> 100%"
                if t_max >= self._cfg.emergency_at
                else "Emergency cool requested -> 100%"
            )
            return await self._trip_emergency(decision, msg)

        # 3. Temperature hand-over to iDRAC with hysteresis (fan-control.sh AUTO_AT/BACK_AT).
        if t_max >= self._cfg.auto_at:
            self.state.latched_auto = True
            return await self._trip_auto(
                decision, SafetyFlag.AUTO_TEMP, f"CPU {t_max:.0f}C >= auto_at ({self._cfg.auto_at:.0f})"
            )
        if self.state.latched_auto:
            if t_max > self._cfg.back_at:
                return await self._trip_auto(
                    decision,
                    SafetyFlag.AUTO_TEMP,
                    f"CPU {t_max:.0f}C >= auto_at ({self._cfg.auto_at:.0f})",
                )
            self.state.latched_auto = False

        # 4. IPMI command failures. Latch for ipmi_retry_s: restoring iDRAC auto succeeds
        # and resets the backend failure counter, so without a latch we would retry
        # manual control every few seconds and flap between manual and auto forever.
        if ipmi_failures >= IPMI_FAIL_THRESHOLD and now >= self.state.ipmi_trip_until:
            self.state.ipmi_trip_until = now + self._cfg.ipmi_retry_s
        if now < self.state.ipmi_trip_until:
            return await self._trip_auto(
                decision,
                SafetyFlag.IPMI_FAILURE,
                f"IPMI fan command failures; iDRAC auto for {self._cfg.ipmi_retry_s:.0f}s",
            )

        # 5. We hold manual fan control but cannot see the fans: give control back.
        if commanded_pcts is not None and not self.fan_data_fresh(snap, now):
            return await self._trip_auto(
                decision, SafetyFlag.IPMI_FAILURE, "Fan RPM data stale under manual control"
            )

        # 6. Fan failure: run every remaining fan at 100 %.
        ff = self._check_fan_failure(snap, commanded_pcts, now)
        if ff is not None:
            self._set_flag(SafetyFlag.FAN_FAILURE)
            decision.skip_mode = True
            decision.force_emergency = True
            decision.command = FanCommand(kind="per_fan", fan_pcts=self._fan_fail_cmd(len(snap.fans)))
            decision.event_message = ff
            await self._record_trip(decision, SafetyFlag.FAN_FAILURE, ff, level="error")
            return decision

        # All clear.
        self.state.in_idrac_auto = False
        if self.state.active_trip is not None:
            decision.cleared_trip = self.state.active_trip
            self.state.active_trip = None
            if self._storage:
                await self._storage.insert_event("info", "safety", f"Cleared: {decision.cleared_trip.value}")
        return decision

    # ------------------------------------------------------------------ trips
    async def _trip_auto(self, decision: SafetyDecision, flag: SafetyFlag, msg: str) -> SafetyDecision:
        self._set_flag(flag)
        self.state.in_idrac_auto = True
        decision.force_idrac_auto = True
        decision.command = FanCommand(kind="idrac_auto")
        decision.skip_mode = True
        decision.event_message = msg
        await self._record_trip(decision, flag, msg, level="warning")
        return decision

    async def _trip_emergency(self, decision: SafetyDecision, msg: str) -> SafetyDecision:
        self._set_flag(SafetyFlag.EMERGENCY_TEMP)
        self.state.in_idrac_auto = False
        decision.force_emergency = True
        decision.command = FanCommand(kind="global_pct", global_pct=100)
        decision.skip_mode = True
        decision.event_message = msg
        await self._record_trip(decision, SafetyFlag.EMERGENCY_TEMP, msg, level="error")
        return decision

    async def _record_trip(self, decision: SafetyDecision, flag: SafetyFlag, msg: str, *, level: str) -> None:
        """Mark the trip and persist an event only on transition (not every tick)."""
        if self.state.active_trip != flag:
            self.state.active_trip = flag
            self.state.last_trip_message = msg
            decision.new_trip = True
            if self._storage:
                await self._storage.insert_event(level, "safety", msg)

    # ------------------------------------------------------------ fan failure
    def _check_fan_failure(
        self, snap: SensorSnapshot, commanded_pcts: list[int] | None, now: float
    ) -> str | None:
        if commanded_pcts is None:
            # iDRAC owns the fans; it does its own failure handling.
            self.state.fan_fail_since.clear()
            return None
        failed_msg: str | None = None
        for i, cmd in enumerate(commanded_pcts):
            if i >= len(snap.fans):
                break
            rpm = snap.fans[i].rpm
            if cmd < FAN_FAIL_MIN_CMD_PCT or rpm >= FAN_FAIL_MAX_RPM:
                self.state.fan_fail_since.pop(i, None)
                self.state.fan_fail_fans.discard(i)
                continue
            since = self.state.fan_fail_since.setdefault(i, now)
            if now - since >= FAN_FAIL_HOLD_S:
                self.state.fan_fail_fans.add(i)
                failed_msg = failed_msg or f"Fan {i + 1} failed: commanded {cmd}% but {rpm} RPM"
        return failed_msg

    def _fan_fail_cmd(self, n: int) -> list[int]:
        # All fans at 100 %. The failed fan is commanded too: it may be a stuck
        # fan that recovers, and a 100 % command can never reduce cooling.
        return [100] * n


class SlewLimiter:
    """Rate-limits fan changes, tracking the speed each fan is *actually* commanded.

    Tracking real hardware state (instead of a per-mode value) keeps transitions
    smooth in both directions: Emergency 100 % -> Curve ramps down, and leaving
    iDRAC auto starts from EASE_FROM_AUTO_PCT like fan-control.sh.
    """

    def __init__(self, cfg: SafetyConfig, fan_count: int) -> None:
        self._cfg = cfg
        self._n = fan_count
        # None = fans under iDRAC control, actual speed unknown.
        self.current: list[int] | None = None

    def update_config(self, cfg: SafetyConfig) -> None:
        self._cfg = cfg

    def note_applied(self, cmd: FanCommand) -> None:
        """Record a command that bypassed slewing (safety override, iDRAC auto)."""
        if cmd.kind == "idrac_auto":
            self.current = None
        elif cmd.kind == "global_pct" and cmd.global_pct is not None:
            self.current = [cmd.global_pct] * self._n
        elif cmd.kind == "per_fan" and cmd.fan_pcts:
            self.current = list(cmd.fan_pcts)

    def step(self, cmd: FanCommand) -> FanCommand:
        """Return `cmd` slewed one tick from the current state, with floor applied."""
        if cmd.kind == "global_pct" and cmd.global_pct is not None:
            targets = [cmd.global_pct] * self._n
        elif cmd.kind == "per_fan" and cmd.fan_pcts:
            targets = (list(cmd.fan_pcts) + [cmd.fan_pcts[-1]] * self._n)[: self._n]
        else:
            return cmd
        cur = self.current if self.current is not None else [EASE_FROM_AUTO_PCT] * self._n
        out: list[int] = []
        for c, t in zip(cur, targets, strict=True):
            t = max(self._cfg.min_pct, min(100, int(t)))
            if t > c:
                c = min(t, c + self._cfg.up_step)
            elif t < c:
                c = max(t, c - self._cfg.down_step)
            out.append(max(self._cfg.min_pct, min(100, c)))
        self.current = out
        if len(set(out)) == 1:
            return FanCommand(kind="global_pct", global_pct=out[0])
        return FanCommand(kind="per_fan", fan_pcts=out)
