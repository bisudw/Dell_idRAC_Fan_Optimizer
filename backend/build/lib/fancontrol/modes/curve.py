"""Curve mode — port of fan-control.sh piecewise linear + slew."""

from __future__ import annotations

from fancontrol.hardware.base import FanCommand
from fancontrol.modes.base import ControlMode, EngineContext, ModeDecision, ModeName


def target_for_temp(t: int, curve: list[tuple[int, int]]) -> int:
    """Match bash `target_for`: integer linear interpolation between knots."""
    prev_t: int | None = None
    prev_p: int | None = None
    for pt, pp in curve:
        if prev_t is None:
            if t <= pt:
                return pp
        elif t <= pt:
            # Integer division like bash arithmetic
            return prev_p + (pp - prev_p) * (t - prev_t) // (pt - prev_t)
        prev_t, prev_p = pt, pp
    return prev_p if prev_p is not None else curve[-1][1]


class CurveMode:
    name: ModeName = "curve"

    def on_enter(self, ctx: EngineContext) -> None:
        pass

    def on_exit(self) -> None:
        pass

    def decide(self, ctx: EngineContext) -> ModeDecision:
        curve = ctx.config.curve.parsed_points()
        temps = [s.temp_c for s in ctx.snap.sockets if s.temp_c is not None]
        if not temps:
            return ModeDecision(command=FanCommand(kind="noop"), desired_global_pct=None)
        t = int(max(temps))
        tgt = target_for_temp(t, curve)
        return ModeDecision(
            command=FanCommand(kind="global_pct", global_pct=tgt),
            desired_global_pct=tgt,
        )