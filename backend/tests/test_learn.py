"""Learn mode must recover the simulator's hidden fan->socket influence matrix."""

from __future__ import annotations

import numpy as np
import pytest

from fancontrol.config import AppConfig, HardwareConfig
from fancontrol.hardware.base import SensorSnapshot
from fancontrol.hardware.mock import MockBackend
from fancontrol.modes.base import EngineContext
from fancontrol.modes.learn import LearnMode, LearnParams
from fancontrol.safety import SafetyState


def _ctx(hw: MockBackend, cfg: AppConfig, with_inlet: bool = True) -> EngineContext:
    p = hw.snapshot_partial()
    snap = SensorSnapshot(ts=p.ts, sockets=p.sockets or [], fans=p.fans or [], fans_ts=p.fans_ts,
                          inlet_temp=p.inlet_temp if with_inlet else None, power_w=p.power_w)
    return EngineContext(snap=snap, safety=SafetyState(), config=cfg, active_mode_name="learn",
                         fan_count=hw.fan_count, now=hw.sim_time)


async def run_learn(hw: MockBackend, params: LearnParams, with_inlet: bool = True) -> LearnMode:
    cfg = AppConfig()
    learn = LearnMode()
    learn.configure(params)
    learn.on_enter(_ctx(hw, cfg, with_inlet))
    while learn.state == "running" and hw.sim_time < 50_000:
        await hw.apply_command(learn.decide(_ctx(hw, cfg, with_inlet)).command)
        hw.advance(2.0)
    return learn


@pytest.mark.asyncio
async def test_learn_recovers_influence_matrix():
    hw = MockBackend(HardwareConfig(), seed=7)
    hw.manual_clock = True
    for s in range(2):
        hw.set_forced_load(s, 50)
    learn = await run_learn(hw, LearnParams(sweep_hold_s=10))
    assert learn.state == "done"
    model = learn.analyze()
    G = np.array(model.G)
    truth = hw.influence_matrix
    assert np.allclose(G, truth, atol=0.02), f"\nlearned\n{G.round(3)}\ntruth\n{truth.round(3)}"
    # The dominant fan for each socket must be identified correctly.
    assert G[0].argmin() == truth[0].argmin() and G[1].argmin() == truth[1].argmin()
    assert model.fan_map == list(range(6))
    # PWM->RPM fit close to the simulator (1800 + 120*pct, +-5 % per fan).
    assert abs(model.rpm(0, 50) - 7800) < 600
    assert all(30 < t < 80 for t in model.tau_s)


@pytest.mark.asyncio
async def test_learn_compensates_room_temperature_swings():
    """AC cycling (+-2 C, 20 min period) is as large as a fan's effect. Measuring the
    rise above inlet keeps the learned gains accurate; absolute temps do not."""

    async def learned(with_inlet: bool) -> np.ndarray:
        hw = MockBackend(HardwareConfig(), seed=11)
        hw.manual_clock = True
        hw.inlet_amp_c = 2.0
        hw.inlet_period_s = 1200.0
        for s in range(2):
            hw.set_forced_load(s, 50)
        learn = await run_learn(hw, LearnParams(sweep_hold_s=10), with_inlet=with_inlet)
        assert learn.state == "done"
        model = learn.analyze()
        assert model.quality["inlet_compensated"] is with_inlet
        return np.abs(np.array(model.G) - hw.influence_matrix)

    err_comp = await learned(True)
    err_abs = await learned(False)
    assert err_comp.max() < 0.03, f"compensated max error {err_comp.max():.3f}"
    assert err_comp.mean() < err_abs.mean(), f"comp {err_comp.mean():.4f} vs abs {err_abs.mean():.4f}"


@pytest.mark.asyncio
async def test_learn_abort():
    hw = MockBackend(HardwareConfig(), seed=1)
    hw.manual_clock = True
    cfg = AppConfig()
    learn = LearnMode()
    learn.on_enter(_ctx(hw, cfg))
    learn.decide(_ctx(hw, cfg))
    learn.abort("safety")
    assert learn.state == "aborted"
    with pytest.raises(ValueError):
        learn.analyze()
