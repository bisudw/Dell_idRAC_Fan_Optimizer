"""Mode plugin interface shared by all control modes."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal, Protocol, runtime_checkable

from fancontrol.config import AppConfig
from fancontrol.hardware.base import FanCommand, SensorSnapshot
from fancontrol.safety import SafetyState

ModeName = Literal["idrac_auto", "curve", "manual", "emergency", "learn", "optimized"]


@dataclass
class EngineContext:
    """Read-only view a mode gets each tick."""

    snap: SensorSnapshot
    safety: SafetyState
    config: AppConfig
    active_mode_name: ModeName
    fan_count: int
    now: float = 0.0
    # Speeds the fans are actually commanded to right now (None = iDRAC owns them).
    commanded_pcts: list[int] | None = None


@dataclass
class ModeDecision:
    """Output of a mode's decide(); the engine applies slew limits and the floor afterwards."""

    command: FanCommand
    desired_global_pct: int | None = None
    note: str | None = None
    # Optional per-socket diagnostics shown on the dashboard gauges.
    targets: list[float | None] | None = None
    preds: list[float | None] | None = None
    # Learn mode needs exact speeds for step tests, so it may opt out of slewing.
    bypass_slew: bool = False


@runtime_checkable
class ControlMode(Protocol):
    """Each mode implements decide(); the engine applies safety and slew afterwards."""

    name: ModeName

    def decide(self, ctx: EngineContext) -> ModeDecision:
        """Compute the desired fan command from the current state. Must not block."""
        ...

    def on_enter(self, ctx: EngineContext) -> None:
        """Called when this mode becomes active."""
        ...

    def on_exit(self) -> None:
        """Called when leaving this mode."""
        ...
