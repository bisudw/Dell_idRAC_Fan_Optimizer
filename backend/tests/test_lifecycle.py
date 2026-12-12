"""Engine lifecycle around Learn, models and experiments (mock backend)."""

from __future__ import annotations

import asyncio

import pytest

from fancontrol.experiments import ArmSpec, ExperimentSpec
from fancontrol.safety import SafetyDecision
from test_optimizer import true_model


async def _drain(engine) -> None:
    while engine._bg_tasks:
        await asyncio.gather(*list(engine._bg_tasks), return_exceptions=True)


@pytest.mark.asyncio
async def test_learn_rejects_bad_params(engine):
    with pytest.raises(ValueError):
        await engine.set_mode("learn", {"base_pct": 60, "step_pct": 50})
    assert engine.effective_mode != "learn"


@pytest.mark.asyncio
async def test_learn_forces_sim_load_and_releases(engine):
    await engine.set_mode("learn")
    assert all(v == 50.0 for v in engine.hw._forced_load.values())
    await engine.set_mode("curve")
    assert all(v is None for v in engine.hw._forced_load.values())
    assert engine.learn.state == "aborted"  # leaving mid-run aborts


@pytest.mark.asyncio
async def test_learn_completion_stores_model_and_optimizes(engine):
    await engine.set_mode("learn")
    engine.learn.analyze = lambda inlet=None: true_model(engine.hw)  # type: ignore[method-assign]
    engine.learn.state = "done"
    await engine._tick()
    await _drain(engine)
    assert engine.learn.state == "complete"
    assert engine.effective_mode == "optimized"
    row = await engine.storage.get_model()
    assert row is not None and row["active"]
    assert engine.optimized.unavailable_reason(6) is None
    assert all(v is None for v in engine.hw._forced_load.values())


@pytest.mark.asyncio
async def test_learn_model_with_warnings_waits_in_curve(engine):
    await engine.set_mode("learn")
    m = true_model(engine.hw)
    m.quality = {"warnings": ["noisy"]}
    engine.learn.analyze = lambda inlet=None: m  # type: ignore[method-assign]
    engine.learn.state = "done"
    await engine._tick()
    await _drain(engine)
    assert engine.effective_mode == "curve"
    assert engine.optimized.unavailable_reason(6) is None  # stored and usable on request


@pytest.mark.asyncio
async def test_learn_analysis_failure_goes_to_curve(engine):
    await engine.set_mode("learn")

    def boom(inlet=None):
        raise ValueError("missing step data")

    engine.learn.analyze = boom  # type: ignore[method-assign]
    engine.learn.state = "done"
    await engine._tick()
    await _drain(engine)
    assert engine.learn.state == "failed"
    assert engine.effective_mode == "curve"
    assert await engine.storage.get_model() is None


@pytest.mark.asyncio
async def test_safety_override_aborts_learn(engine):
    await engine.set_mode("learn")
    await engine._learn_housekeeping(SafetyDecision(skip_mode=True, event_message="stale"))
    assert engine.learn.state == "aborted"
    assert engine.effective_mode == "curve"


@pytest.mark.asyncio
async def test_active_model_loaded_on_restart(engine):
    model_id = await engine.storage.save_model("thermal", true_model(engine.hw).to_dict(), activate=True)
    engine.optimized.set_model(None)
    await engine._load_active_model()
    assert engine.optimized.unavailable_reason(6) is None
    assert engine.optimized.model_id == model_id


@pytest.mark.asyncio
async def test_activate_model_checks_fan_count(engine):
    d = true_model(engine.hw).to_dict()
    d["fans"] = 4
    bad = await engine.storage.save_model("thermal", d, activate=False)
    with pytest.raises(ValueError):
        await engine.activate_model(bad)
    with pytest.raises(ValueError):
        await engine.activate_model(9999)


@pytest.mark.asyncio
async def test_experiment_runs_arms_and_restores_mode(engine, monkeypatch):
    await engine.set_mode("idrac_auto")
    # Arms of 1 "minute" pass in a fraction of a second via a fast clock.
    import fancontrol.experiments as ex
    clock = [1_000_000.0]

    def fake_time() -> float:
        clock[0] += 15.0
        return clock[0]

    real_sleep = asyncio.sleep

    async def fake_sleep(_s: float) -> None:
        await real_sleep(0)

    monkeypatch.setattr(ex.time, "time", fake_time)
    monkeypatch.setattr(ex.asyncio, "sleep", fake_sleep)
    spec = ExperimentSpec(arms=[ArmSpec(mode="curve", minutes=1), ArmSpec(mode="idrac_auto", minutes=1)],
                          repeats=2, sim_load_pct=40)
    exp_id = await engine.experiments.start(spec)
    await engine.experiments.task
    row = await engine.storage.get_experiment(exp_id)
    assert row["results"]["status"] == "done"
    assert [a["mode"] for a in row["results"]["arms"]] == ["curve", "idrac_auto"] * 2
    assert set(row["results"]["summary"]) == {"curve", "idrac_auto"}
    assert row["ended_ts"] is not None
    assert engine.effective_mode == "idrac_auto"
    assert all(v is None for v in engine.hw._forced_load.values())


@pytest.mark.asyncio
async def test_operator_mode_change_cancels_experiment(engine):
    await engine.set_mode("curve")
    spec = ExperimentSpec(arms=[ArmSpec(mode="idrac_auto", minutes=30), ArmSpec(mode="curve", minutes=30)])
    exp_id = await engine.experiments.start(spec)
    await asyncio.sleep(0.05)
    await engine.apply_manual(global_pct=55)
    await asyncio.gather(engine.experiments.task, return_exceptions=True)
    assert engine.effective_mode == "manual"
    row = await engine.storage.get_experiment(exp_id)
    assert row["results"]["status"] == "cancelled"


@pytest.mark.asyncio
async def test_emergency_cancels_experiment(engine):
    await engine.set_mode("curve")
    spec = ExperimentSpec(arms=[ArmSpec(mode="idrac_auto", minutes=30), ArmSpec(mode="curve", minutes=30)])
    await engine.experiments.start(spec)
    await asyncio.sleep(0.05)
    await engine.set_emergency(True)
    await asyncio.gather(engine.experiments.task, return_exceptions=True)
    assert engine.effective_mode == "emergency"


@pytest.mark.asyncio
async def test_experiment_rejects_optimized_without_model(engine):
    with pytest.raises(ValueError):
        await engine.experiments.start(ExperimentSpec())
