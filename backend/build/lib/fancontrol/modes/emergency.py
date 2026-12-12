"""Emergency cool — 100% until released."""

from __future__ import annotations

from fancontrol.hardware.base import FanCommand
from fancontrol.modes.base import EngineContext, ModeDecision, ModeName


class EmergencyMode:
    name: ModeName = "emergency"

    def __init__(self) -> None:
        self.active: bool = False

    def on_enter(self, ctx: EngineContext) -> None:
        self.active = True

    def on_exit(self) -> None:
        self.active = False

    def decide(self, ctx: EngineContext) -> ModeDecision:
        return ModeDecision(
            command=FanCommand(kind="global_pct", global_pct=100),
            desired_global_pct=100,
        )