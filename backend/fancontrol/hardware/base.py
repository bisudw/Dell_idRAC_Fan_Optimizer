"""Hardware backend protocol and shared types."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal, Protocol, runtime_checkable


@dataclass
class SocketReading:
    """Per-socket thermal and load snapshot."""

    socket: int
    temp_c: float | None = None
    core_max_c: float | None = None
    load_pct: float = 0.0
    # Set only when a fresh package/coretemp (or IPMI fallback) read succeeded.
    temp_ts: float | None = None

    def copy(self) -> SocketReading:
        return SocketReading(self.socket, self.temp_c, self.core_max_c, self.load_pct, self.temp_ts)


@dataclass
class FanReading:
    rpm: int = 0
    cmd_pct: int | None = None


@dataclass
class SensorSnapshot:
    """Aggregated reading at one instant."""

    ts: float
    sockets: list[SocketReading] = field(default_factory=list)
    inlet_temp: float | None = None
    exhaust_temp: float | None = None
    fans: list[FanReading] = field(default_factory=list)
    power_w: float | None = None
    # Freshness timestamps — values may be held across failed reads for UI grey-out.
    fans_ts: float | None = None
    inlet_ts: float | None = None
    exhaust_ts: float | None = None
    power_ts: float | None = None


@dataclass
class FanCommand:
    """How to command fans this control tick."""

    kind: Literal["idrac_auto", "global_pct", "per_fan", "noop"]
    global_pct: int | None = None
    fan_pcts: list[int] | None = None  # length = fan_count when per_fan


@runtime_checkable
class HardwareBackend(Protocol):
    """Async interface to sensors and IPMI fan control."""

    fan_control_supported: bool
    fan_count: int
    socket_count: int
    is_mock: bool

    async def startup(self) -> None:
        """Firmware check, topology setup, etc."""

    async def shutdown(self) -> None:
        """Restore iDRAC auto on exit."""

    def restore_auto_sync(self) -> None:
        """Synchronous best-effort iDRAC auto (crash/atexit path). Idempotent."""

    async def read_fast(self) -> PartialSnapshot:
        """hwmon CPU temps + per-socket load (no IPMI)."""

    async def read_slow(self) -> PartialSnapshot:
        """IPMI fan RPM, IPMI temps, power (serialized IPMI lock in ipmi backend)."""

    async def apply_command(self, cmd: FanCommand) -> None:
        """Apply fan command; track failures for safety."""

    @property
    def consecutive_fan_cmd_failures(self) -> int:
        """Incremented on apply_command failure, reset on success."""


@dataclass
class PartialSnapshot:
    """Partial update merged by collector."""

    ts: float
    sockets: list[SocketReading] | None = None
    inlet_temp: float | None = None
    exhaust_temp: float | None = None
    fans: list[FanReading] | None = None
    power_w: float | None = None
    inlet_ts: float | None = None
    exhaust_ts: float | None = None
    fans_ts: float | None = None
    power_ts: float | None = None