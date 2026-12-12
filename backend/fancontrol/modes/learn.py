"""Learn mode — phase 4 (stub)."""

from __future__ import annotations

from fancontrol.hardware.base import FanCommand
from fancontrol.modes.base import EngineContext, ModeDecision, ModeName


class LearnMode:
    name: ModeName = "learn"
    def unavailable_reason(self) -> str | None:
        return "not implemented yet"

    def on_enter(self, ctx: EngineContext) -> None:
        pass

    def on_exit(self) -> None:
        pass

    def decide(self, ctx: EngineContext) -> ModeDecision:
        return ModeDecision(
            command=FanCommand(kind="noop"),
            note="Learn mode not yet available",
        )