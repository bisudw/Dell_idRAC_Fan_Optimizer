"""Manual fan percentages with timeout revert. Safety rules stay active."""

from __future__ import annotations

import time

from fancontrol.hardware.base import FanCommand
from fancontrol.modes.base import EngineContext, ModeDecision, ModeName

DEFAULT_MANUAL_PCT = 50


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

    def touch(self) -> None:
        """Restart the timeout: an operator adjusting sliders is still present."""
        self.started_ts = time.time()

    def set_global(self, pct: int) -> None:
        self.global_pct = int(pct)
        self.fan_pcts = None
        self.touch()

    def set_fans(self, pcts: list[int]) -> None:
        self.fan_pcts = [int(p) for p in pcts]
        self.global_pct = None
        self.touch()

    def remaining_s(self, ctx: EngineContext) -> float:
        return max(0.0, self.started_ts + ctx.config.manual.timeout_min * 60 - time.time())

    def timed_out(self, ctx: EngineContext) -> bool:
        return self.remaining_s(ctx) <= 0

    def decide(self, ctx: EngineContext) -> ModeDecision:
        if self.fan_pcts is not None:
            return ModeDecision(command=FanCommand(kind="per_fan", fan_pcts=list(self.fan_pcts)))
        pct = self.global_pct if self.global_pct is not None else DEFAULT_MANUAL_PCT
        return ModeDecision(command=FanCommand(kind="global_pct", global_pct=pct), desired_global_pct=pct)
