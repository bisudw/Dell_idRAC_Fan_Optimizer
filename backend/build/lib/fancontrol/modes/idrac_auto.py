"""Hand control to iDRAC — observe only."""

from __future__ import annotations

from fancontrol.hardware.base import FanCommand
from fancontrol.modes.base import EngineContext, ModeDecision, ModeName


class IdracAutoMode:
    name: ModeName = "idrac_auto"

    def on_enter(self, ctx: EngineContext) -> None:
        pass

    def on_exit(self) -> None:
        pass

    def decide(self, ctx: EngineContext) -> ModeDecision:
        return ModeDecision(command=FanCommand(kind="idrac_auto"))