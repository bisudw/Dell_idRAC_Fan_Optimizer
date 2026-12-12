"""Thermal simulator backend for Windows dev and pytest."""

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


@dataclass
class MockFaultState:
    """Injected faults for tests."""

    fan_failed: set[int] = field(default_factory=set)
    sensor_timeout: bool = False
    ipmi_fail_next_n: int = 0
    fan_read_fail: bool = False  # simulate ipmitool sdr fan failure (fans=None)


class MockBackend:
    """First-order thermal model with hidden influence matrix G."""

    def __init__(self, cfg: HardwareConfig) -> None:
        self.fan_count = cfg.fan_count
        self.socket_count = cfg.socket_count
        self.is_mock = True
        self.fan_control_supported = True
        self._sim_speed = max(0.01, cfg.sim_speed)
        self._failures = 0
        self.faults = MockFaultState()

        # Hidden ground truth: delta T_ss per % PWM (negative cooling)
        # Fans 0-2 cool socket 0 more; 3-5 cool socket 1 more
        self._G = np.array(
            [
                [-0.08, -0.07, -0.06, -0.02, -0.015, -0.01],
                [-0.02, -0.015, -0.01, -0.08, -0.07, -0.06],
            ],
            dtype=float,
        )
        self._tau = np.array([45.0, 50.0])
        self._T = np.array([35.0, 36.0])
        self._T_inlet = 24.0
        self._inlet_drift_phase = random.random() * math.pi * 2

        self._pwm = np.full(self.fan_count, 25.0)
        self._rpm_target = np.array([1800 + 120 * 25.0] * self.fan_count)
        self._rpm = self._rpm_target.copy()
        self._rpm_lag_tau = 2.0

        self._load = np.array([15.0, 12.0])
        self._forced_load: dict[int, float | None] = {0: None, 1: None}
        self._burst_t0 = time.monotonic()
        self._manual_mode = False
        self._last_pcts: list[int] | None = None
        self._last_real_ts = time.monotonic()
        self._sim_time = 0.0
        self._lock = asyncio.Lock()
        self._sync_auto_restored = False

    @property
    def consecutive_fan_cmd_failures(self) -> int:
        return self._failures

    @property
    def influence_matrix(self) -> np.ndarray:
        """Expose for learn-mode tests in later phases."""
        return self._G.copy()

    async def startup(self) -> None:
        logger.info("Mock hardware backend started (sim_speed=%.2f)", self._sim_speed)

    async def shutdown(self) -> None:
        await self.apply_command(FanCommand(kind="idrac_auto"))

    def restore_auto_sync(self) -> None:
        if self._sync_auto_restored:
            return
        self._sync_auto_restored = True
        self._manual_mode = False
        self._last_pcts = None
        logger.info("mock sync restore: iDRAC auto state")

    def set_forced_load(self, socket: int, pct: float | None) -> None:
        if 0 <= socket < self.socket_count:
            self._forced_load[socket] = pct

    async def read_fast(self) -> PartialSnapshot:
        await self._step_physics()
        ts = time.time()
        if self.faults.sensor_timeout:
            return PartialSnapshot(
                ts=ts,
                sockets=[SocketReading(socket=i, temp_c=None) for i in range(self.socket_count)],
            )
        return PartialSnapshot(ts=ts, sockets=self._socket_readings(ts))

    async def read_slow(self) -> PartialSnapshot:
        await self._step_physics()
        ts = time.time()
        fans = None
        fans_ts = None
        if not self.faults.fan_read_fail:
            fans = [
                FanReading(
                    rpm=0 if i in self.faults.fan_failed else int(self._rpm[i]),
                    cmd_pct=int(self._pwm[i]) if self._last_pcts else None,
                )
                for i in range(self.fan_count)
            ]
            fans_ts = ts
        power = 150.0 + float(self._load.sum()) * 3.5 + float(self._rpm.sum()) / 500.0
        return PartialSnapshot(
            ts=ts,
            sockets=self._socket_readings(ts) if not self.faults.sensor_timeout else [
                SocketReading(socket=i, temp_c=None) for i in range(self.socket_count)
            ],
            inlet_temp=self._T_inlet,
            exhaust_temp=float(self._T.max()) + 8.0,
            inlet_ts=ts,
            exhaust_ts=ts,
            fans=fans,
            fans_ts=fans_ts,
            power_w=power,
            power_ts=ts,
        )

    def _socket_readings(self, ts: float) -> list[SocketReading]:
        out: list[SocketReading] = []
        for s in range(self.socket_count):
            t = float(self._T[s])
            out.append(
                SocketReading(
                    socket=s,
                    temp_c=t,
                    core_max_c=t + random.uniform(0, 2),
                    load_pct=float(self._load[s]),
                    temp_ts=ts,
                )
            )
        return out

    async def apply_command(self, cmd: FanCommand) -> None:
        async with self._lock:
            if self.faults.ipmi_fail_next_n > 0:
                self.faults.ipmi_fail_next_n -= 1
                self._failures += 1
                raise RuntimeError("injected ipmi failure")
            try:
                if cmd.kind == "idrac_auto":
                    self._manual_mode = False
                    # iDRAC auto: fans follow internal curve ~40-70% based on temp
                    auto_pct = int(min(70, max(40, 30 + self._T.max() * 0.5)))
                    self._pwm[:] = auto_pct
                    self._last_pcts = None
                elif cmd.kind == "noop":
                    pass
                elif cmd.kind == "global_pct":
                    assert cmd.global_pct is not None
                    self._manual_mode = True
                    self._pwm[:] = cmd.global_pct
                    self._last_pcts = [cmd.global_pct] * self.fan_count
                elif cmd.kind == "per_fan":
                    assert cmd.fan_pcts is not None
                    self._manual_mode = True
                    for i, p in enumerate(cmd.fan_pcts):
                        self._pwm[i] = p
                    self._last_pcts = list(cmd.fan_pcts)
                self._failures = 0
            except Exception:
                self._failures += 1
                raise

    async def _step_physics(self) -> None:
        async with self._lock:
            now = time.monotonic()
            dt_real = now - self._last_real_ts
            self._last_real_ts = now
            dt = dt_real * self._sim_speed
            if dt <= 0:
                return
            self._sim_time += dt
            self._update_workload(dt)
            self._T_inlet = 24.0 + 1.5 * math.sin(self._sim_time / 120 + self._inlet_drift_phase)

            # RPM first-order lag toward PWM curve
            for i in range(self.fan_count):
                if i in self.faults.fan_failed:
                    self._rpm[i] = 0
                    continue
                target = 1800 + 120 * self._pwm[i] + random.uniform(-30, 30)
                alpha = 1 - math.exp(-dt / self._rpm_lag_tau)
                self._rpm[i] += (target - self._rpm[i]) * alpha

            airflow = self._rpm / 6000.0  # normalized
            u = self._pwm
            u_ref = 30.0
            # Steady-state offset from influence matrix
            for s in range(self.socket_count):
                coupling = float(np.dot(self._G[s], u - u_ref))
                heat = self._load[s] * 0.35  # W-like load proxy
                R_air = 1.0 / (0.3 + float(airflow[s % 3] + airflow[min(s + 3, 5)]) / 2)
                dT = (heat * R_air + coupling + self._T_inlet - self._T[s]) / self._tau[s]
                self._T[s] += dT * dt
                self._T[s] += random.uniform(-0.02, 0.02)

    def _update_workload(self, dt: float) -> None:
        for s in range(self.socket_count):
            if self._forced_load[s] is not None:
                self._load[s] = float(self._forced_load[s])
                continue
        t = self._sim_time
        if int(t // 90) % 3 == 0:
            self._load[0] = 20 + 10 * math.sin(t / 15)
            self._load[1] = 15 + 8 * math.cos(t / 18)
        elif int(t // 90) % 3 == 1:
            self._load[:] = [55, 50]
        else:
            self._load[:] = [8, 7]