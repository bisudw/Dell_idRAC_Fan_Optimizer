"""Trace the optimizer tick by tick on the simulator at a fixed load.

Usage (from backend/):  .venv\\Scripts\\python -m tools.sim_trace [load] [minutes]
"""

from __future__ import annotations

import asyncio
import sys

from fancontrol.config import AppConfig, HardwareConfig
from fancontrol.hardware.base import SensorSnapshot
from fancontrol.hardware.mock import MockBackend
from fancontrol.modes.base import EngineContext
from fancontrol.modes.optimized import OptimizedMode
from fancontrol.safety import SafetyState, SlewLimiter
from tests.test_optimizer import true_model


async def main(load: float, minutes: float) -> None:
    cfg = AppConfig()
    hw = MockBackend(HardwareConfig(), seed=3)
    hw.manual_clock = True
    for s in range(2):
        hw.set_forced_load(s, load)
    opt = OptimizedMode()
    opt.set_model(true_model(hw))
    slew = SlewLimiter(cfg.safety, 6)
    for k in range(int(minutes * 30)):
        p = hw.snapshot_partial()
        snap = SensorSnapshot(ts=p.ts, sockets=p.sockets or [], fans=p.fans or [], fans_ts=p.fans_ts)
        ctx = EngineContext(snap=snap, safety=SafetyState(), config=cfg, active_mode_name="optimized",
                            fan_count=6, now=hw.sim_time, commanded_pcts=slew.current)
        if k == 0:
            opt.on_enter(ctx)
        dec = opt.decide(ctx)
        cmd = slew.step(dec.command)
        await hw.apply_command(cmd)
        hw.advance(2.0)
        if k % 15 == 0:
            i = opt.last_info
            print(f"t={hw.sim_time:6.0f} T={[s.temp_c for s in snap.sockets]} true={hw._T.round(1)} "
                  f"tss={i.get('t_ss')} tgt={dec.targets} trim={i.get('trim')} conf={i.get('confidence')} "
                  f"want={dec.command.fan_pcts} cur={slew.current} err={i.get('pred_err')}")


if __name__ == "__main__":
    asyncio.run(main(float(sys.argv[1]) if len(sys.argv) > 1 else 80,
                     float(sys.argv[2]) if len(sys.argv) > 2 else 20))
