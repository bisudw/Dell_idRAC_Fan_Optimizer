"""Mode plugin interface — Learn and Optimized plug in later."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal, Protocol, runtime_checkable

from fancontrol.config import AppConfig
from fancontrol.hardware.base import FanCommand, SensorSnapshot
from fancontrol.safety import SafetyState

ModeName = Literal["idrac_auto", "curve", "manual", "emergency", "learn", "optimized"]


@dataclass
class EngineContext:
    """Read-only view modes need for decisions."""

    snap: SensorSnapshot
    safety: SafetyState
    config: AppConfig
    active_mode_name: ModeName
    fan_count: int


@dataclass
class ModeDecision:
    """Output of a mode's decide() — before safety slew/floor."""

    command: FanCommand
    desired_global_pct: int | None = None
    note: str | None = None


@runtime_checkable
class ControlMode(Protocol):
    """Each mode implements decide(); engine applies safety slew afterward."""

    name: ModeName

    def decide(self, ctx: EngineContext) -> ModeDecision:
        """Compute desired fan command from current state."""
        ...

    def on_enter(self, ctx: EngineContext) -> None:
        """Called when this mode becomes active."""
        ...

    def on_exit(self) -> None:
        """Called when leaving this mode."""
        ...