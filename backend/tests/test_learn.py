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


def _ctx(hw: MockBackend, cfg: AppConfig) -> EngineContext:
    p = hw.snapshot_partial()
    snap = SensorSnapshot(ts=p.ts, sockets=p.sockets or [], fans=p.fans or [], fans_ts=p.fans_ts,
                          inlet_temp=p.inlet_temp, power_w=p.power_w)
    return EngineContext(snap=snap, safety=SafetyState(), config=cfg, active_mode_name="learn",
                         fan_count=hw.fan_count, now=hw.sim_time)


async def run_learn(hw: MockBackend, params: LearnParams) -> LearnMode:
    cfg = AppConfig()
    learn = LearnMode()
    learn.configure(params)
    learn.on_enter(_ctx(hw, cfg))
    while learn.state == "running" and hw.sim_time < 50_000:
        await hw.apply_command(learn.decide(_ctx(hw, cfg)).command)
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
