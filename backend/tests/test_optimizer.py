"""Closed-loop optimizer tests on the simulator, compared against Curve mode."""

from __future__ import annotations

import numpy as np
import pytest

from fancontrol.config import AppConfig, HardwareConfig
from fancontrol.hardware.base import FanCommand, SensorSnapshot
from fancontrol.hardware.mock import MockBackend
from fancontrol.model.acoustics import combined_noise_db
from fancontrol.model.thermal import ThermalModel
from fancontrol.modes.base import EngineContext
from fancontrol.modes.curve import CurveMode
from fancontrol.modes.optimized import OptimizedMode, load_target
from fancontrol.safety import SafetyState, SlewLimiter


def true_model(hw: MockBackend, scale: float = 1.0) -> ThermalModel:
    return ThermalModel(
        sockets=2, fans=6, G=(hw.influence_matrix * scale).tolist(), tau_s=[40.0, 48.0], base_pct=30,
        rpm_fit=[[1800.0, 120.0, 0.0]] * 6, fan_map=list(range(6)),
    )


async def run(mode, hw: MockBackend, minutes: float, load: float, dt: float = 2.0):
    cfg = AppConfig()
    slew = SlewLimiter(cfg.safety, hw.fan_count)
    for s in range(2):
        hw.set_forced_load(s, load)
    temps, noise, pcts = [], [], []
    steps = int(minutes * 60 / dt)
    for k in range(steps):
        p = hw.snapshot_partial()
        snap = SensorSnapshot(ts=p.ts, sockets=p.sockets or [], fans=p.fans or [], fans_ts=p.fans_ts)
        ctx = EngineContext(snap=snap, safety=SafetyState(), config=cfg, active_mode_name=mode.name,
                            fan_count=6, now=hw.sim_time, commanded_pcts=slew.current)
        if k == 0:
            mode.on_enter(ctx)
        cmd = slew.step(mode.decide(ctx).command)
        await hw.apply_command(cmd)
        hw.advance(dt)
        if k > steps // 2:  # second half: steady behaviour
            temps.append(max(s.temp_c for s in snap.sockets))
            noise.append(combined_noise_db(snap.fans))
            pcts.append(slew.current)
    return np.array(temps), float(np.mean(noise)), np.array(pcts)


@pytest.mark.asyncio
@pytest.mark.parametrize("load", [10, 50, 80])
async def test_optimizer_meets_target_and_is_not_louder_than_curve(load):
    cfg = AppConfig()
    target = load_target(load, cfg.optimizer.target_idle, cfg.optimizer.target_load)

    hw_c = MockBackend(HardwareConfig(), seed=3); hw_c.manual_clock = True
    t_curve, n_curve, _ = await run(CurveMode(), hw_c, 30, load)

    hw_o = MockBackend(HardwareConfig(), seed=3); hw_o.manual_clock = True
    opt = OptimizedMode(); opt.set_model(true_model(hw_o))
    t_opt, n_opt, pcts = await run(opt, hw_o, 30, load)

    # Mean of the 1 C-quantised, jittery reading stays at/below target.
    assert t_opt.mean() <= target + 1.0, (t_opt.mean(), target)
    assert t_opt.max() < cfg.safety.auto_at
    if t_curve.mean() <= t_opt.mean() + 0.5:
        # Where Curve is not simply running hotter, the optimizer must be at least as quiet.
        assert n_opt <= n_curve + 0.5, (n_opt, n_curve)
    # It should use the fans that matter: fans over each socket run faster than far ones.
    mean_u = pcts.mean(axis=0)
    if mean_u.max() - mean_u.min() > 2:
        assert mean_u[0] >= mean_u[2] and mean_u[3] >= mean_u[5]


@pytest.mark.asyncio
async def test_optimizer_tolerates_wrong_model():
    """A model that overestimates cooling 2x must still hold temperature (trim + adapter + guard)."""
    cfg = AppConfig()
    hw = MockBackend(HardwareConfig(), seed=5); hw.manual_clock = True
    opt = OptimizedMode(); opt.set_model(true_model(hw, scale=2.0))
    temps, _, _ = await run(opt, hw, 40, 60)
    target = load_target(60, cfg.optimizer.target_idle, cfg.optimizer.target_load)
    assert temps.mean() <= target + 2.0
    assert temps.max() < cfg.safety.auto_at


@pytest.mark.asyncio
async def test_load_step_stays_below_auto_and_settles():
    """Idle -> 90 % load jump: must stay below auto_at and settle at target, no oscillation."""
    cfg = AppConfig()
    hw = MockBackend(HardwareConfig(), seed=11); hw.manual_clock = True
    opt = OptimizedMode(); opt.set_model(true_model(hw))
    await run(opt, hw, 10, 10)          # settle at idle (fans at minimum)
    temps, _, pcts = await run(opt, hw, 20, 90)
    assert temps.max() < cfg.safety.auto_at
    assert abs(temps[-60:].mean() - cfg.optimizer.target_load) < 1.5
    # No limit cycle: duty in the settled tail varies little.
    assert np.ptp(pcts[-60:], axis=0).max() <= 8


@pytest.mark.asyncio
async def test_unreachable_target_goes_full_speed():
    """If even 100 % cannot reach target according to the model, command 100 % everywhere."""
    hw = MockBackend(HardwareConfig(), seed=1)
    opt = OptimizedMode(); opt.set_model(true_model(hw))
    G = opt.model.g()
    # Offset so high that c + G*100 is still above a 68 C target.
    c = np.array([68.0, 68.0]) - G @ np.full(6, 100.0) + 1.0
    u, status = opt._solve(opt.model, G, c, np.array([68.0, 68.0]), 15)
    assert status.startswith("infeasible") and np.all(u == 100)


@pytest.mark.asyncio
async def test_end_to_end_learn_then_optimize():
    from fancontrol.modes.learn import LearnParams
    from tests.test_learn import run_learn

    cfg = AppConfig()
    hw = MockBackend(HardwareConfig(), seed=21); hw.manual_clock = True
    for s in range(2):
        hw.set_forced_load(s, 50)
    learn = await run_learn(hw, LearnParams(sweep_hold_s=10))
    opt = OptimizedMode(); opt.set_model(learn.analyze())
    temps, noise, _ = await run(opt, hw, 30, 65)
    target = load_target(65, cfg.optimizer.target_idle, cfg.optimizer.target_load)
    assert temps.mean() <= target + 1.0
    # Confidence is neutral until 10 checks: require real validation, not the default.
    assert opt.last_info["checks"] >= 10
    assert opt.last_info["confidence"] > 0.8


@pytest.mark.asyncio
@pytest.mark.parametrize("scale", [3.0, 0.33])
async def test_wrong_model_still_holds_target(scale):
    """A model whose fan gains are 3x too strong or 3x too weak must still keep the
    CPU at target: the observer offset acts as integral action, so model error may
    cost noise but never cooling."""
    cfg = AppConfig()
    hw = MockBackend(HardwareConfig(), seed=3); hw.manual_clock = True
    opt = OptimizedMode(); opt.set_model(true_model(hw, scale))
    temps, _, pcts = await run(opt, hw, 40, 80)
    target = load_target(80, cfg.optimizer.target_idle, cfg.optimizer.target_load)
    assert temps.max() <= target + 2.5 and temps.max() < cfg.safety.auto_at
    assert abs(temps[-60:].mean() - target) < 1.5
    assert np.ptp(pcts[-60:], axis=0).max() <= 8  # no limit cycle


def test_solver_prefers_fans_near_hot_socket():
    """Only CPU1 needs cooling: fans 1-3 (which mostly cool CPU1) must carry the load."""
    hw = MockBackend(HardwareConfig(), seed=1)
    opt = OptimizedMode(); opt.set_model(true_model(hw))
    G = opt.model.g()
    c = np.array([75.0, 50.0])  # CPU1 hot, CPU2 cool at zero duty
    u, status = opt._solve(opt.model, G, c, np.array([65.0, 65.0]), 15)
    assert status == "ok"
    assert u[:3].mean() > u[3:].mean() + 10
