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
from fancontrol.modes.optimized import LinearPlant, OptimizedMode, load_target
from fancontrol.safety import SafetyState, SlewLimiter


def true_model(hw: MockBackend, scale: float = 1.0) -> ThermalModel:
    return ThermalModel(
        sockets=2, fans=6, G=(hw.influence_matrix * scale).tolist(), tau_s=[40.0, 48.0], base_pct=30,
        rpm_fit=[[1800.0, 120.0, 0.0]] * 6, fan_map=list(range(6)),
    )


def no_probe_cfg() -> AppConfig:
    """Governor tests check the curve envelope; probing deliberately leaves it."""
    cfg = AppConfig()
    cfg.optimizer.probe = False
    return cfg


async def run(mode, hw: MockBackend, minutes: float, load: float | None, dt: float = 2.0,
              start_pct: int | None = None, record_after_s: float | None = None,
              cfg: AppConfig | None = None, on_tick=None):
    """Closed loop; records the second half (default) or everything after record_after_s.
    load=None keeps the simulator's own workload. on_tick(k, snap, decision) is a hook."""
    cfg = cfg or no_probe_cfg()
    slew = SlewLimiter(cfg.safety, hw.fan_count)
    if start_pct is not None:  # e.g. Learn's sweep left the fans at this duty
        slew.current = [start_pct] * hw.fan_count
        await hw.apply_command(FanCommand(kind="global_pct", global_pct=start_pct))
        hw.advance(120.0)
    if load is not None:
        for s in range(2):
            hw.set_forced_load(s, load)
    temps, noise, pcts = [], [], []
    steps = int(minutes * 60 / dt)
    for k in range(steps):
        p = hw.snapshot_partial()
        snap = SensorSnapshot(ts=p.ts, sockets=p.sockets or [], fans=p.fans or [], fans_ts=p.fans_ts,
                              inlet_temp=p.inlet_temp, exhaust_temp=p.exhaust_temp)
        ctx = EngineContext(snap=snap, safety=SafetyState(), config=cfg, active_mode_name=mode.name,
                            fan_count=6, now=hw.sim_time, commanded_pcts=slew.current)
        if k == 0:
            mode.on_enter(ctx)
        decision = mode.decide(ctx)
        if on_tick is not None:
            on_tick(k, snap, decision)
        cmd = slew.step(decision.command)
        await hw.apply_command(cmd)
        hw.advance(dt)
        first = steps // 2 if record_after_s is None else int(record_after_s / dt)
        if k > first:  # default: second half = steady behaviour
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
    u, status = opt._solve(LinearPlant(opt.model, None), c, np.array([68.0, 68.0]), 15)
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
    c = np.array([75.0, 50.0])  # CPU1 hot, CPU2 cool at zero duty
    u, status = opt._solve(LinearPlant(opt.model, None), c, np.array([65.0, 65.0]), 15)
    assert status == "ok"
    assert u[:3].mean() > u[3:].mean() + 10


@pytest.mark.asyncio
async def test_real_r720_incident_idle_learn_is_flagged_and_optimized_stays_quiet():
    """Reproduces the first real run (Dec 2026): Learn with base 20 % / step 10 % on an
    idle R720, where fans move the CPUs only ~0.2 degC per 10 % step. The model was
    noise but had no warning, Optimized was activated from 100 % fans, and it held
    ~70 % for minutes with the CPUs 5-10 degC below target.
    Now: the model must carry warnings (so it is never auto-activated) and, even if a
    user activates it, Optimized must not stay louder than the curve while cool."""
    from fancontrol.modes.curve import target_for_temp
    from fancontrol.modes.learn import LearnParams
    from test_learn import run_learn

    cfg = AppConfig()
    hw = MockBackend(HardwareConfig(), seed=5); hw.manual_clock = True
    hw._G = hw._G * 0.25  # R720 at idle: fans barely matter
    for s in range(2):
        hw.set_forced_load(s, 10)
    learn = await run_learn(hw, LearnParams(base_pct=20, step_pct=10, sweep_hold_s=10))
    model = learn.analyze()
    warnings = model.quality["warnings"]
    assert any("load was only" in w for w in warnings), warnings
    assert any("Step size 10%" in w for w in warnings), warnings
    assert any("strongest fan changed it by only" in w for w in warnings), warnings

    # The user may still choose Optimized by hand: start at 100 % like after Learn.
    opt = OptimizedMode(); opt.set_model(model)
    temps, _, pcts = await run(opt, hw, 20, 10, start_pct=100)
    curve = np.array([target_for_temp(int(t), cfg.curve.parsed_points()) for t in temps])
    target = load_target(10, cfg.optimizer.target_idle, cfg.optimizer.target_load)
    assert temps.max() < target, "test premise: CPUs stay below target"
    # Second half of the run: never louder than the curve (down-slew from 100 % is done).
    assert np.all(pcts.max(axis=1) <= curve + 1), f"max duty {pcts.max()} vs curve {curve.max()}"


# Model #1 as learned on the real R720 (base 20 %, step 10 %, ~10 % load): noise plus
# one spurious -0.40 (a load change during the fan-5 step).
R720_MODEL_1_G = [
    [0.0, -0.0803, -0.0491, -0.0789, -0.0675, -0.0275],
    [0.0, 0.0, 0.0, 0.0, -0.3957, 0.0],
]


@pytest.mark.asyncio
async def test_real_r720_model_1_does_not_run_louder_than_curve_when_cool():
    """With the real bad model, Optimized held ~70 % for 7 min with the CPUs at
    44-50 degC (target 55). It must come down to the curve's duty instead."""
    from fancontrol.modes.curve import target_for_temp

    cfg = AppConfig()
    hw = MockBackend(HardwareConfig(), seed=5); hw.manual_clock = True
    hw._G = hw._G * 0.25
    model = ThermalModel(sockets=2, fans=6, G=R720_MODEL_1_G, tau_s=[10.0, 64.4], base_pct=20,
                         rpm_fit=[[900.0, 205.0, -0.4]] * 6, fan_map=list(range(6)))
    opt = OptimizedMode(); opt.set_model(model)
    # Check everything after the down-slew from 100 % (3 % per 2 s tick, ~60 s).
    temps, _, pcts = await run(opt, hw, 20, 10, start_pct=100, record_after_s=70)
    curve = np.array([target_for_temp(int(t), cfg.curve.parsed_points()) for t in temps])
    assert temps.max() < cfg.safety.auto_at
    assert np.all(pcts.max(axis=1) <= curve + 1), f"max duty {pcts.max()} vs curve {curve.max()}"
