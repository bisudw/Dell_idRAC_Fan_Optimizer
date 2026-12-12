"""Manual fan percentages with timeout revert."""

from __future__ import annotations

import time

from fancontrol.hardware.base import FanCommand
from fancontrol.modes.base import EngineContext, ModeDecision, ModeName


class ManualMode:
    name: ModeName = "manual"

    def __init__(self) -> None:
        self.global_pct: int | None = None
        self.fan_pcts: list[int] | None = None
        self.started_ts: float = 0.0
        self.previous_mode: ModeName = "curve"

    def on_enter(self, ctx: EngineContext) -> None:
        self.started_ts = time.time()

    def on_exit(self) -> None:
        self.global_pct = None
        self.fan_pcts = None

    def set_global(self, pct: int) -> None:
        self.global_pct = pct
        self.fan_pcts = None

    def set_fans(self, pcts: list[int]) -> None:
        self.fan_pcts = list(pcts)
        self.global_pct = None

    def timed_out(self, ctx: EngineContext) -> bool:
        mins = ctx.config.manual.timeout_min
        return (time.time() - self.started_ts) >= mins * 60

    def decide(self, ctx: EngineContext) -> ModeDecision:
        if self.fan_pcts is not None:
            return ModeDecision(
                command=FanCommand(kind="per_fan", fan_pcts=self.fan_pcts),
            )
        pct = self.global_pct if self.global_pct is not None else 50
        return ModeDecision(
            command=FanCommand(kind="global_pct", global_pct=pct),
            desired_global_pct=pct,
        )