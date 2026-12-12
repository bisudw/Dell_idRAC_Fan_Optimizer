"""Thermal simulator backend for Windows development and pytest.

Physics per socket s (first order):
    T_ss = T_inlet + BASE_RISE + LOAD_GAIN * load_s + sum_i G[s][i] * (u_i - U_REF)
    dT/dt = (T_ss - T) / tau_s
G is a hidden ground truth (fans 1-3 mostly cool CPU1, fans 4-6 mostly CPU2) that
Learn mode should recover. Numbers are tuned to look like an R720: ~40 C idle,
~60-65 C under load at 30 % fans, auto hand-over reachable under full load.
"""

from __future__ import annotations

import asyncio
import logging
import math
import random
import time
from dataclasses import dataclass, field

import numpy as np

from fancontrol.config import HardwareConfig
from fancontrol.hardware.base import FanCommand, FanReading, PartialSnapshot, SocketReading

logger = logging.getLogger(__name__)

U_REF = 30.0
BASE_RISE = 12.0
LOAD_GAIN = 0.45
RPM_MIN = 1800.0
RPM_PER_PCT = 120.0


@dataclass
class MockFaultState:
    """Injected faults for tests."""

    fan_failed: set[int] = field(default_factory=set)
    sensor_timeout: bool = False
    ipmi_fail_next_n: int = 0
    fan_read_fail: bool = False  # simulate an ipmitool sdr fan failure (fans=None)


class MockBackend:
    """First-order thermal model with a hidden influence matrix G."""

    def __init__(self, cfg: HardwareConfig, *, seed: int | None = None) -> None:
        self.fan_count = cfg.fan_count
        self.socket_count = cfg.socket_count
        self.is_mock = True
        self.fan_control_supported = True
        self._sim_speed = max(0.01, cfg.sim_speed)
        self._rng = random.Random(seed)
        self._failures = 0
        self.faults = MockFaultState()

        g = np.array(
            [
                [-0.110, -0.090, -0.070, -0.030, -0.020, -0.012],
                [-0.025, -0.020, -0.012, -0.110, -0.090, -0.070],
            ],
            dtype=float,
        )
        self._G = g[: self.socket_count, : self.fan_count]
        self._tau = np.array([40.0, 48.0])[: self.socket_count]
        self._T = np.full(self.socket_count, 40.0)
        self._T_inlet = 24.0
        self._phase = self._rng.random() * math.pi * 2
        # Room temperature swing (tests raise it to mimic AC cycling).
        self.inlet_amp_c = 1.5
        self.inlet_period_s = 1200 * math.pi  # ~63 min

        self._pwm = np.full(self.fan_count, 40.0)  # iDRAC-ish start
        self._rpm = RPM_MIN + RPM_PER_PCT * self._pwm
        self._rpm_gain = np.array([1.0 + self._rng.uniform(-0.05, 0.05) for _ in range(self.fan_count)])
        self._rpm_lag_tau = 2.0

        # Opt-in airflow physics (as measured on the real R720): the fan term is
        # K @ (1000/rpm - 1000/rpm_ref), strongly diminishing at high rpm. K is chosen
        # so the slope at U_REF equals G, i.e. both physics agree around 30 %.
        self.airflow_physics = False
        rpm_ref = RPM_MIN + RPM_PER_PCT * U_REF
        self._K = -self._G * rpm_ref ** 2 / (1000.0 * RPM_PER_PCT)

        self._load = np.full(self.socket_count, 15.0)
        self._forced_load: dict[int, float | None] = {s: None for s in range(self.socket_count)}
        self._manual_mode = False
        self._last_real = time.monotonic()
        self._sim_time = 0.0
        # Tests drive the clock with advance(); live runs follow wall time * sim_speed.
        self.manual_clock = False
        self._sync_auto_restored = False

    # ----------------------------------------------------------- properties
    @property
    def consecutive_fan_cmd_failures(self) -> int:
        return self._failures

    @property
    def influence_matrix(self) -> np.ndarray:
        """Ground truth, for tests only."""
        return self._G.copy()

    @property
    def airflow_matrix(self) -> np.ndarray:
        """Ground truth K for airflow physics (degC * krpm), for tests only."""
        return self._K.copy()

    @property
    def sim_time(self) -> float:
        return self._sim_time

    # ------------------------------------------------------------ lifecycle
    async def startup(self) -> None:
        logger.info("Mock hardware backend started (sim_speed=%.2f)", self._sim_speed)

    async def shutdown(self) -> None:
        await self.apply_command(FanCommand(kind="idrac_auto"))

    def restore_auto_sync(self) -> None:
        if self._sync_auto_restored:
            return
        self._sync_auto_restored = True
        self._manual_mode = False
        logger.info("mock sync restore: iDRAC auto state")

    def set_forced_load(self, socket: int, pct: float | None) -> None:
        if 0 <= socket < self.socket_count:
            self._forced_load[socket] = pct

    # ---------------------------------------------------------------- reads
    def _now(self) -> float:
        return self._sim_time if self.manual_clock else time.time()

    async def read_fast(self) -> PartialSnapshot:
        self._auto_step()
        ts = self._now()
        if self.faults.sensor_timeout:
            return PartialSnapshot(ts=ts, sockets=[SocketReading(socket=i) for i in range(self.socket_count)])
        return PartialSnapshot(ts=ts, sockets=self._socket_readings(ts))

    async def read_slow(self) -> PartialSnapshot:
        self._auto_step()
        return self.snapshot_partial()

    def snapshot_partial(self) -> PartialSnapshot:
        ts = self._now()
        fans = None
        if not self.faults.fan_read_fail:
            fans = [
                FanReading(rpm=0 if i in self.faults.fan_failed else int(self._rpm[i]),
                           cmd_pct=int(self._pwm[i]) if self._manual_mode else None)
                for i in range(self.fan_count)
            ]
        power = 110.0 + float(self._load.sum()) * 1.6 + float((self._rpm / 1000.0) ** 3 @ np.ones(self.fan_count)) * 0.25
        return PartialSnapshot(
            ts=ts,
            sockets=None if self.faults.sensor_timeout else self._socket_readings(ts),
            inlet_temp=float(round(self._T_inlet)),  # R720 inlet sensor reports whole degrees
            # Real R720: CPUs ~56 C, inlet ~22 C -> exhaust ~32 C (rise ~30 % of CPU-inlet).
            exhaust_temp=round(self._T_inlet + 0.3 * (float(self._T.mean()) - self._T_inlet), 1),
            inlet_ts=ts,
            exhaust_ts=ts,
            fans=fans,
            fans_ts=ts if fans is not None else None,
            power_w=round(power, 1),
            power_ts=ts,
        )

    def _socket_readings(self, ts: float) -> list[SocketReading]:
        out = []
        for s in range(self.socket_count):
            # coretemp reports whole degrees plus real per-read jitter; keep both so
            # the learner and optimizer are tested against realistic data.
            t = float(round(self._T[s] + self._rng.gauss(0, 0.5)))
            out.append(SocketReading(socket=s, temp_c=t, core_max_c=t + self._rng.choice([0, 1, 2, 3]),
                                     load_pct=round(float(self._load[s]), 1), temp_ts=ts))
        return out

    # -------------------------------------------------------------- control
    async def apply_command(self, cmd: FanCommand) -> None:
        if self.faults.ipmi_fail_next_n > 0:
            self.faults.ipmi_fail_next_n -= 1
            self._failures += 1
            raise RuntimeError("injected ipmi failure")
        if cmd.kind == "idrac_auto":
            self._manual_mode = False
        elif cmd.kind == "global_pct" and cmd.global_pct is not None:
            self._manual_mode = True
            self._pwm[:] = max(0, min(100, cmd.global_pct))
        elif cmd.kind == "per_fan" and cmd.fan_pcts:
            self._manual_mode = True
            for i, p in enumerate(cmd.fan_pcts[: self.fan_count]):
                self._pwm[i] = max(0, min(100, p))
        self._failures = 0

    # -------------------------------------------------------------- physics
    def _auto_step(self) -> None:
        if self.manual_clock:
            return
        now = time.monotonic()
        dt = (now - self._last_real) * self._sim_speed
        self._last_real = now
        self.advance(dt)

    def advance(self, dt: float) -> None:
        """Advance the simulation by `dt` simulated seconds (sub-stepped for stability)."""
        while dt > 0:
            h = min(dt, 1.0)
            self._step(h)
            dt -= h

    def _step(self, dt: float) -> None:
        self._sim_time += dt
        self._update_workload()
        self._T_inlet = 24.0 + self.inlet_amp_c * math.sin(2 * math.pi * self._sim_time / self.inlet_period_s + self._phase)
        if not self._manual_mode:
            # iDRAC's own loop: roughly 30-60 % depending on temperature.
            self._pwm[:] = min(60.0, max(30.0, 30.0 + (float(self._T.max()) - 50.0) * 1.5))
        for i in range(self.fan_count):
            target = 0.0 if i in self.faults.fan_failed else (RPM_MIN + RPM_PER_PCT * self._pwm[i]) * self._rpm_gain[i]
            self._rpm[i] += (target - self._rpm[i]) * (1 - math.exp(-dt / self._rpm_lag_tau))
        # Effective duty follows actual RPM, so a failed fan stops cooling.
        u_eff = (self._rpm / self._rpm_gain - RPM_MIN) / RPM_PER_PCT
        if self.airflow_physics:
            rpm_nom = np.maximum(RPM_MIN + RPM_PER_PCT * u_eff, 500.0)
            fan = self._K @ (1000.0 / rpm_nom - 1000.0 / (RPM_MIN + RPM_PER_PCT * U_REF))
        else:
            fan = self._G @ (u_eff - U_REF)
        t_ss = self._T_inlet + BASE_RISE + LOAD_GAIN * self._load + fan
        self._T += (t_ss - self._T) * (1 - np.exp(-dt / self._tau))
        self._T += np.array([self._rng.gauss(0, 0.01) for _ in range(self.socket_count)])

    def _update_workload(self) -> None:
        t = self._sim_time
        phase = int(t // 300) % 3  # 5-minute idle / busy / bursty cycle
        for s in range(self.socket_count):
            forced = self._forced_load[s]
            if forced is not None:
                self._load[s] = forced
            elif phase == 0:
                self._load[s] = 8 + 3 * math.sin(t / 20 + s)
            elif phase == 1:
                self._load[s] = 55 + 5 * math.sin(t / 30 + s)
            else:
                self._load[s] = 25 + 20 * max(0.0, math.sin(t / 15 + 2 * s))
