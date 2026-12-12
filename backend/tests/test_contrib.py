"""Statistical fan contribution model, governor, probing and priority presets.

The simulator runs airflow physics here (fan term ~ 1000/rpm, as measured on the
real R720), so the contribution model is tested against the shape it assumes.
"""

from __future__ import annotations

import numpy as np
import pytest

from fancontrol.config import AppConfig, HardwareConfig
from fancontrol.hardware.base import FanCommand, SensorSnapshot
from fancontrol.hardware.mock import RPM_MIN, RPM_PER_PCT, MockBackend
from fancontrol.model.acoustics import combined_noise_db
from fancontrol.model.contrib import ContribModel, SocketFit, contrib_keys, fit_contrib
from fancontrol.modes.base import EngineContext
from fancontrol.modes.curve import CurveMode
from fancontrol.modes.optimized import ContribPlant, OptimizedMode, load_target
from fancontrol.safety import SafetyState, SlewLimiter
from fancontrol.storage import Storage


def airflow_hw(seed: int) -> MockBackend:
    hw = MockBackend(HardwareConfig(), seed=seed)
    hw.manual_clock = True
    hw.airflow_physics = True
    return hw


def true_contrib(hw: MockBackend, g: np.ndarray | None = None) -> ContribModel:
    """The simulator's ground truth as a contribution model (narrow intervals)."""
    K = hw.airflow_matrix if g is None else g
    fits = [SocketFit(a=0.0, b=0.45, g=list(map(float, K[s])), g_lo=list(map(float, K[s] * 0.95)),
                      g_hi=list(map(float, K[s] * 1.05)), r2=0.9, resid_sd=0.5) for s in range(2)]
    return ContribModel(sockets=2, fans=6, tau_s=45.0, fits=fits,
                        rpm_fit=[[RPM_MIN, RPM_PER_PCT, 0.0]] * 6, exhaust_rise_p50=None,
                        n_rows=10_000, span_h=24.0)


async def simulate(mode, hw: MockBackend, minutes: float, cfg: AppConfig, load: float | None = None,
                   dt: float = 2.0, record_every_s: float = 10.0, refit_every_s: float | None = None):
    """Closed loop. Returns stored-history-like rows (one per record_every_s) and the
    per-tick (max temp, noise, duties) of the second half."""
    slew = SlewLimiter(cfg.safety, hw.fan_count)
    if load is not None:
        for s in range(2):
            hw.set_forced_load(s, load)
    keys = contrib_keys(6, 2)
    rows: dict[str, list[float]] = {k: [] for k in ["ts", *keys]}
    tail_t, tail_n, tail_u, notes = [], [], [], []
    steps = int(minutes * 60 / dt)
    last_rec = last_fit = -1e9
    for k in range(steps):
        p = hw.snapshot_partial()
        snap = SensorSnapshot(ts=p.ts, sockets=p.sockets or [], fans=p.fans or [], fans_ts=p.fans_ts,
                              inlet_temp=p.inlet_temp, exhaust_temp=p.exhaust_temp)
        ctx = EngineContext(snap=snap, safety=SafetyState(), config=cfg, active_mode_name=mode.name,
                            fan_count=6, now=hw.sim_time, commanded_pcts=slew.current)
        if k == 0:
            mode.on_enter(ctx)
        dec = mode.decide(ctx)
        notes.append(dec.note)
        await hw.apply_command(slew.step(dec.command))
        if hw.sim_time - last_rec >= record_every_s:
            last_rec = hw.sim_time
            rows["ts"].append(hw.sim_time)
            rows["inlet_temp"].append(snap.inlet_temp)
            rows["exhaust_temp"].append(snap.exhaust_temp)
            for s in snap.sockets:
                rows[f"cpu{s.socket}_temp"].append(s.temp_c)
                rows[f"cpu{s.socket}_load"].append(s.load_pct)
            for i, f in enumerate(snap.fans):
                rows[f"fan{i}_rpm"].append(f.rpm)
                rows[f"fan{i}_cmd_pct"].append(slew.current[i] if slew.current else np.nan)
        if refit_every_s and hw.sim_time - last_fit >= refit_every_s and isinstance(mode, OptimizedMode):
            last_fit = hw.sim_time
            m = fit_contrib({k2: np.array(v, dtype=float) for k2, v in rows.items()}, 6, 2)
            if m is not None:
                mode.set_contrib(m, int(hw.sim_time))
        hw.advance(dt)
        if k > steps // 2:
            tail_t.append(max(s.temp_c for s in snap.sockets))
            tail_n.append(combined_noise_db(snap.fans))
            tail_u.append(list(slew.current))
    return ({k: np.array(v, dtype=float) for k, v in rows.items()},
            np.array(tail_t), float(np.mean(tail_n)), np.array(tail_u), notes)


def no_probe() -> AppConfig:
    cfg = AppConfig()
    cfg.optimizer.probe = False
    return cfg


# ------------------------------------------------------------------ the fit
@pytest.mark.asyncio
async def test_probing_lets_the_fit_find_which_fans_cool_which_cpu():
    """Curve mode moves all fans together, so no statistics can tell them apart.
    Optimized without a model follows the curve and probes one fan at a time;
    after a few hours the fit must name the fans that really cool each CPU."""
    cfg = AppConfig()
    cfg.optimizer.probe_s = 240
    cfg.optimizer.probe_rest_s = 120
    hw = airflow_hw(seed=4)
    opt = OptimizedMode()
    rows, *_ = await simulate(opt, hw, 6 * 60, cfg, refit_every_s=1800)
    m = fit_contrib(rows, 6, 2)
    assert m is not None and m.usable_reason() is None
    assert sum(opt.probe_counts) >= 15 and min(opt.probe_counts) >= 2
    sh = m.shares()
    # Truth: fans 1-3 carry ~80 % of CPU1's cooling, fans 4-6 ~80 % of CPU2's.
    assert sh[0, :3].sum() > 0.6, sh.round(2)
    assert sh[1, 3:].sum() > 0.6, sh.round(2)
    assert int(np.argmax(m.g()[0])) in (0, 1, 2) and int(np.argmax(m.g()[1])) in (3, 4, 5)
    # Predicted total effect 15 % -> 100 % is within 35 % of the truth.
    truth = true_contrib(hw)
    lo, hi = np.full(6, 15.0), np.full(6, 100.0)
    want = truth.fan_term(lo) - truth.fan_term(hi)
    got = m.fan_term(lo) - m.fan_term(hi)
    assert np.all(np.abs(got - want) < 0.35 * want), (got, want)


def test_fit_needs_enough_clean_data():
    ts = np.arange(50) * 10.0
    rows = {"ts": ts, "inlet_temp": np.full(50, 24.0)}
    for k in contrib_keys(6, 2):
        rows.setdefault(k, np.full(50, 40.0))
    assert fit_contrib(rows, 6, 2) is None
    # Missing required keys -> no fit (instead of a crash).
    assert fit_contrib({"ts": np.arange(500) * 10.0}, 6, 2) is None


def test_uncorrelated_model_is_not_used():
    """A fit that found no fan cooling must not govern (it would demand 100 %)."""
    hw = airflow_hw(seed=1)
    m = true_contrib(hw, g=np.zeros((2, 6)))
    assert m.usable_reason() is not None
    opt = OptimizedMode(); opt.set_contrib(m, 1)
    assert opt.plant_reason(6, 2) is not None


def test_implausible_or_noisy_fits_are_not_used():
    """Seen on a time-compressed simulator: a fit claiming 38 C from 15 -> 100 % fans
    (real R720: ~12 C) with +/-6 C scatter. Such a model must not govern."""
    hw = airflow_hw(seed=1)
    huge = true_contrib(hw, g=hw.airflow_matrix * 4)
    assert "implausible" in (huge.usable_reason() or "")
    noisy = true_contrib(hw)
    noisy.fits[1].resid_sd = 6.0
    assert "noisy" in (noisy.usable_reason() or "")
    assert true_contrib(hw).usable_reason() is None


# --------------------------------------------------------------- governor
def test_fans_that_do_not_cool_stay_at_minimum():
    """User's example: if fan 5 hardly cools CPU1, a hot CPU1 must not spin fan 5 up."""
    hw = airflow_hw(seed=1)
    g = np.array([[30.0, 25.0, 20.0, 1.0, 0.2, 0.0],
                  [0.0, 0.5, 1.0, 30.0, 0.0, 20.0]])  # fan 5 cools nothing
    plant = ContribPlant(true_contrib(hw, g), 1)
    opt = OptimizedMode()
    u_min = np.full(6, 15.0)
    # CPU1 needs 6 C of cooling beyond minimum fans; CPU2 is fine.
    c = np.array([64.0, 50.0]) - plant.h(u_min) + 6.0
    u, status = opt._solve(plant, c, np.array([64.0, 64.0]), 15)
    assert status == "ok", status
    assert u[4] <= 15.5, u.round(1)  # fan 5: no contribution -> minimum
    assert u[3] <= 16 and u[5] <= 16, u.round(1)  # CPU2 fans: not needed
    assert u[:3].min() > 20, u.round(1)  # CPU1's fans do the work
    assert np.all(c + plant.h(u) <= 64.05)


def test_diminishing_returns_spread_airflow_instead_of_maxing_one_fan():
    hw = airflow_hw(seed=1)
    g = np.array([[30.0, 30.0, 30.0, 0, 0, 0], [0, 0, 0, 30.0, 30.0, 30.0]])
    plant = ContribPlant(true_contrib(hw, g), 1)
    u_min = np.full(6, 15.0)
    c = np.array([60.0, 50.0]) - plant.h(u_min) + 5.0
    u, _ = OptimizedMode()._solve(plant, c, np.array([60.0, 60.0]), 15)
    assert np.ptp(u[:3]) < 3 and u[:3].max() < 60, u.round(1)


@pytest.mark.asyncio
@pytest.mark.parametrize("load", [10, 60])
async def test_governor_holds_target_and_is_quieter_than_curve(load):
    cfg = no_probe()
    _, t_c, n_c, _, _ = await simulate(CurveMode(), airflow_hw(seed=3), 30, cfg, load=load)
    hw = airflow_hw(seed=3)
    opt = OptimizedMode(); opt.set_contrib(true_contrib(hw), 1)
    _, t_o, n_o, u_o, _ = await simulate(opt, hw, 30, cfg, load=load)
    target = load_target(load, *cfg.optimizer.targets())
    assert t_o.mean() <= target + 1.0 and t_o.max() < cfg.safety.auto_at
    if t_c.mean() <= t_o.mean() + 0.5:
        assert n_o <= n_c + 0.5, (n_o, n_c)


@pytest.mark.asyncio
async def test_quiet_priority_is_quieter_and_holds_its_target():
    """Quiet (65/70 C) vs Performance (52/65 C) under the same 80 % load."""
    res = {}
    for prio in ("quiet", "performance"):
        cfg = no_probe()
        cfg.optimizer.priority = prio
        hw = airflow_hw(seed=8)
        opt = OptimizedMode(); opt.set_contrib(true_contrib(hw), 1)
        _, t, n, _, _ = await simulate(opt, hw, 40, cfg, load=80)
        target = load_target(80, *cfg.optimizer.targets())
        assert t[-150:].mean() <= target + 1.0, (prio, t[-150:].mean(), target)
        res[prio] = (t.mean(), n)
    assert res["quiet"][1] < res["performance"][1] - 1.0, res
    assert res["quiet"][0] > res["performance"][0], res


def test_priority_targets_validate_against_auto_at():
    cfg = AppConfig()
    assert cfg.optimizer.targets() == (55, 68)  # custom (default): file values
    d = cfg.model_dump()
    d["optimizer"]["priority"] = "quiet"
    assert AppConfig.model_validate(d).optimizer.targets() == (65.0, 70.0)
    d["safety"]["auto_at"] = 72  # 70 + margin 4 > 72
    with pytest.raises(ValueError):
        AppConfig.model_validate(d)


# ---------------------------------------------------------------- probing
def _ctx(cfg, temps, now, pcts):
    from fancontrol.hardware.base import FanReading, SocketReading

    snap = SensorSnapshot(ts=now, sockets=[SocketReading(socket=s, temp_c=t, load_pct=10.0, temp_ts=now)
                                           for s, t in enumerate(temps)],
                          fans=[FanReading(rpm=int(RPM_MIN + RPM_PER_PCT * p)) for p in pcts], fans_ts=now,
                          inlet_temp=24.0, exhaust_temp=34.0)
    return EngineContext(snap=snap, safety=SafetyState(), config=cfg, active_mode_name="optimized",
                         fan_count=6, now=now, commanded_pcts=list(pcts))


def test_probe_runs_only_with_headroom_and_aborts_near_target():
    cfg = AppConfig()  # custom targets: 55 C at idle
    hw = airflow_hw(seed=1)
    opt = OptimizedMode(); opt.set_contrib(true_contrib(hw), 1)
    m = opt.contrib
    m.fits[0].g_hi[2] = m.fits[0].g[2] * 3  # fan 3 is the least resolved
    pcts = [15] * 6
    t = 0.0
    opt.on_enter(_ctx(cfg, [53.0, 53.0], t, pcts))
    # Rest after entering, then no headroom (53 > 55 - 3): no probe.
    for _ in range(300):
        t += 2
        d = opt.decide(_ctx(cfg, [53.0, 53.0], t, pcts))
    assert opt._probe_fan is None and opt.probe_state == "waiting for thermal headroom"
    # Headroom: the least-resolved fan is probed at +20 %.
    t += 2
    d = opt.decide(_ctx(cfg, [45.0, 45.0], t, pcts))
    assert opt._probe_fan == 2 and d.command.fan_pcts[2] >= 35, d.command.fan_pcts
    assert "probing fan 3" in (d.note or "")
    # CPU reaches target - 1: probe ends at once, then rests.
    t += 2
    d = opt.decide(_ctx(cfg, [54.0, 45.0], t, pcts))
    assert opt._probe_fan is None and opt.probe_state == "resting"
    # Next probe picks a different fan.
    t += cfg.optimizer.probe_rest_s + 2
    opt.decide(_ctx(cfg, [45.0, 45.0], t, pcts))
    assert opt._probe_fan not in (None, 2)


def test_probe_off_and_resolved_models_do_not_probe():
    hw = airflow_hw(seed=1)
    cfg = AppConfig()
    opt = OptimizedMode(); opt.set_contrib(true_contrib(hw), 1)  # narrow intervals = resolved
    pcts = [15] * 6
    opt.on_enter(_ctx(cfg, [45.0, 45.0], 0.0, pcts))
    opt.decide(_ctx(cfg, [45.0, 45.0], 0.0, pcts))  # first tick starts the settle rest
    opt.decide(_ctx(cfg, [45.0, 45.0], cfg.optimizer.probe_rest_s + 10, pcts))
    assert opt.probe_state == "resolved" and opt._probe_fan is None
    cfg.optimizer.probe = False
    opt2 = OptimizedMode()
    opt2.on_enter(_ctx(cfg, [45.0, 45.0], 0.0, pcts))
    d = opt2.decide(_ctx(cfg, [45.0, 45.0], 10_000, pcts))
    assert opt2.probe_state == "off" and len(set(d.command.fan_pcts)) == 1


# ------------------------------------------------------------ guards, swap
def test_hot_exhaust_keeps_fans_at_least_at_curve():
    hw = airflow_hw(seed=1)
    cfg = no_probe()
    opt = OptimizedMode(); opt.set_contrib(true_contrib(hw), 1)
    ctx = _ctx(cfg, [50.0, 50.0], 0.0, [15] * 6)
    ctx.snap.exhaust_temp = 24.0 + cfg.optimizer.exhaust_rise_max + 2
    opt.on_enter(ctx)
    d = opt.decide(ctx)
    curve = CurveMode().decide(ctx).command.global_pct
    assert min(d.command.fan_pcts) >= curve and "exhaust" in (d.note or "")


def test_refit_does_not_jump_the_prediction():
    """A refitted model must not change the predicted temperature at the current
    duty (observer offset is shifted), so fan commands do not jump on refit."""
    hw = airflow_hw(seed=1)
    cfg = no_probe()
    opt = OptimizedMode(); opt.set_contrib(true_contrib(hw), 1)
    pcts = [30] * 6
    opt.on_enter(_ctx(cfg, [50.0, 50.0], 0.0, pcts))
    for k in range(30):
        d1 = opt.decide(_ctx(cfg, [50.0, 50.0], 2.0 * k, pcts))
        pcts = d1.command.fan_pcts
    before = opt._c + opt._plant.h(opt._last_u)
    opt.set_contrib(true_contrib(hw, g=hw.airflow_matrix * 1.7), 2)
    opt.decide(_ctx(cfg, [50.0, 50.0], 62.0, pcts))
    assert opt._plant.id == 2
    after_pred = opt._c + opt._plant.h(opt._last_u)
    assert np.all(np.abs(after_pred - before) < 1.5), (before, after_pred)


# ---------------------------------------------------------------- storage
@pytest.mark.asyncio
async def test_storage_rows_and_contrib_models(tmp_path):
    import time as _t

    st = Storage(str(tmp_path / "t.db"), flush_s=60)
    await st.start()
    try:
        t0 = round(_t.time(), 3)  # (old timestamps would be removed by retention)
        await st.enqueue_samples([(t0, "cpu0_temp", 50.0), (t0, "fan0_rpm", 5000.0),
                                  (t0 + 10, "cpu0_temp", 51.0)])
        rows = await st.aligned_rows(["cpu0_temp", "fan0_rpm"], t0 - 1, t0 + 20)  # unflushed rows included
        assert list(rows["ts"]) == [t0, t0 + 10] and list(rows["cpu0_temp"]) == [50.0, 51.0]
        assert rows["fan0_rpm"][0] == 5000.0 and np.isnan(rows["fan0_rpm"][1])
        tid = await st.save_model("thermal", {"G": [[0]]}, activate=True)
        for i in range(25):
            await st.save_contrib_model({"n": i}, keep=20)
        assert (await st.latest_model("contrib"))["data"] == {"n": 24}
        assert (await st.get_model())["id"] == tid  # contrib never becomes "the active model"
        assert [m["kind"] for m in await st.list_models()] == ["thermal"]
        import sqlite3
        with sqlite3.connect(str(tmp_path / "t.db")) as conn:
            assert conn.execute("SELECT COUNT(*) FROM models WHERE kind='contrib'").fetchone()[0] == 20
    finally:
        await st.stop()


@pytest.mark.asyncio
async def test_slow_reads_do_not_delay_event_writes(tmp_path):
    """The control loop awaits event writes (e.g. on an IPMI failure, before the safety
    retry). A multi-second history read or model-fit query must not hold them up."""
    import asyncio
    import time as _t

    st = Storage(str(tmp_path / "t.db"))
    await st.start()
    try:
        slow = asyncio.create_task(st._run_read(_t.sleep, 2.0))
        await asyncio.sleep(0.1)
        t0 = _t.perf_counter()
        await st.insert_event("error", "hardware", "Fan command failed: test")
        assert _t.perf_counter() - t0 < 1.0
        await slow
    finally:
        await st.stop()


@pytest.mark.asyncio
async def test_engine_refit_and_api(engine):
    """Engine fits from stored history and the API reports it."""
    import asyncio
    import time as _t

    now = _t.time()
    rows = []
    rng = np.random.default_rng(0)
    u = np.full(6, 30.0)
    for k in range(400):  # ~67 min of 10 s samples, fans varied independently
        ts = now - 4000 + 10 * k
        if k % 30 == 0:
            u = 15 + 45 * rng.random(6)  # every 5 min, each fan to its own random duty
        rpm = RPM_MIN + RPM_PER_PCT * u
        psi = 1000.0 / rpm
        temps = [24 + 10 + 30 * psi[:3].sum() / 3 * 3, 24 + 10 + 30 * psi[3:].sum() / 3 * 3]
        rows += [(ts, "inlet_temp", 24.0), (ts, "exhaust_temp", 34.0)]
        for s in range(2):
            rows += [(ts, f"cpu{s}_temp", temps[s] + rng.normal(0, 0.3)), (ts, f"cpu{s}_load", 10.0)]
        for i in range(6):
            rows += [(ts, f"fan{i}_rpm", float(rpm[i])), (ts, f"fan{i}_cmd_pct", float(round(u[i])))]
    await engine.storage.enqueue_samples(rows)
    m = await engine.refit_contrib()
    assert m is not None and m.usable_reason() is None
    # Truth is 100 %; ~13 independent 5-min segments leave some leakage.
    assert m.shares()[0, :3].sum() > 0.8 and m.shares()[1, 3:].sum() > 0.8
    p = engine.contrib_payload()
    assert p["model"] is not None and p["usable_reason"] is None and len(p["shares"]) == 2
    assert engine.optimized.plant_reason(6, 2) is None
    # Second refit reads only new samples (incremental cache) and sees the same data.
    n_before = len(engine._contrib_cache["rows"]["ts"])
    await engine.storage.enqueue_samples([(round(_t.time(), 3), "cpu0_temp", 50.0)])
    await asyncio.sleep(0.01)
    await engine.refit_contrib()
    assert len(engine._contrib_cache["rows"]["ts"]) == n_before + 1
