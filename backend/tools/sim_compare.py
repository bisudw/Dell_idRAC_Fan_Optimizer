"""Offline comparison of Curve vs Optimized on the simulator.

Usage (from backend/):  .venv\\Scripts\\python -m tools.sim_compare [minutes]
Prints mean temperature, noise proxy and mean duty per fan at several loads.
"""

from __future__ import annotations

import asyncio
import sys

from fancontrol.config import HardwareConfig
from fancontrol.hardware.mock import MockBackend
from fancontrol.modes.curve import CurveMode
from fancontrol.modes.optimized import OptimizedMode
from tests.test_optimizer import run, true_model


async def compare(load: float, minutes: float) -> None:
    hc = MockBackend(HardwareConfig(), seed=3)
    hc.manual_clock = True
    tc, nc, pc = await run(CurveMode(), hc, minutes, load)
    ho = MockBackend(HardwareConfig(), seed=3)
    ho.manual_clock = True
    opt = OptimizedMode()
    opt.set_model(true_model(ho))
    to, no, po = await run(opt, ho, minutes, load)
    info = opt.last_info
    print(f"load {load:3.0f}% | curve {tc.mean():5.1f}C {nc:5.1f}dB {pc.mean(0).round(0)}"
          f" | optimized {to.mean():5.1f}C {no:5.1f}dB {po.mean(0).round(0)}"
          f" conf={info.get('confidence')} {info.get('solver')}")


if __name__ == "__main__":
    mins = float(sys.argv[1]) if len(sys.argv) > 1 else 30
    for load in (10, 30, 50, 65, 80):
        asyncio.run(compare(load, mins))
