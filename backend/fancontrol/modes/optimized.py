"""Optimized mode — phase 5 (stub)."""

from __future__ import annotations

from fancontrol.hardware.base import FanCommand
from fancontrol.modes.base import EngineContext, ModeDecision, ModeName


class OptimizedMode:
    name: ModeName = "optimized"
    def unavailable_reason(self) -> str | None:
        return "not implemented yet"

    def on_enter(self, ctx: EngineContext) -> None:
        pass

    def on_exit(self) -> None:
        pass

    def decide(self, ctx: EngineContext) -> ModeDecision:
        return ModeDecision(
            command=FanCommand(kind="noop"),
            note="Optimized mode not yet available — use Curve",
        )