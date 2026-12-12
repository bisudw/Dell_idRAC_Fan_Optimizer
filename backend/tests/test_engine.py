"""Engine integration on the mock backend: mode flow and fail-safe paths."""

from __future__ import annotations

import time

import pytest

from fancontrol.hardware.base import FanCommand


@pytest.mark.asyncio
async def test_manual_timeout_reverts(engine):
    await engine.set_mode("curve")
    await engine.apply_manual(global_pct=60)
    assert engine.effective_mode == "manual"
    engine.manual.started_ts = time.time() - 2 * 3600
    await engine._tick()
    assert engine.effective_mode == "curve"


@pytest.mark.asyncio
async def test_shutdown_restores_auto(engine):
    hw = engine.hw
    calls: list[FanCommand] = []
    orig = hw.apply_command

    async def track(cmd: FanCommand):
        calls.append(cmd)
        return await orig(cmd)

    hw.apply_command = track  # type: ignore[method-assign]
    await engine.stop()
    assert any(c.kind == "idrac_auto" for c in calls)


@pytest.mark.asyncio
async def test_optimized_without_model_follows_curve_and_says_why(engine):
    # Always enterable: it follows the curve (plus probing) while it collects data.
    assert await engine.set_mode("optimized") == "optimized"
    assert engine.optimized.plant_reason(6, 2) is not None
    await engine._tick()
    payload = engine._build_tick_payload(engine._build_context())
    assert payload["mode"] == "optimized"
    assert "following curve" in (payload.get("note") or "")


@pytest.mark.asyncio
async def test_repeated_tick_failures_hand_over_to_idrac(engine):
    await engine.set_mode("curve")
    await engine._tick()
    assert engine.commanded_pcts is not None

    def boom(ctx):
        raise RuntimeError("mode bug")

    engine.get_mode("curve").decide = boom  # type: ignore[method-assign]
    for _ in range(2):
        try:
            await engine._tick()
        except RuntimeError:
            engine._tick_failures += 1
            if engine._tick_failures >= 2:
                await engine._fail_safe("test")
    assert engine.commanded_pcts is None  # iDRAC auto


@pytest.mark.asyncio
async def test_emergency_then_ramp_down(engine):
    await engine.set_mode("curve")
    await engine.set_emergency(True)
    await engine._tick()
    assert engine.commanded_pcts == [100] * 6
    await engine.set_emergency(False)
    await engine._tick()
    # Slew limits the drop: one down_step per tick, never a cliff.
    assert engine.commanded_pcts == [100 - engine.config.safety.down_step] * 6


@pytest.mark.asyncio
async def test_ipmi_command_failures_trip_auto(engine):
    await engine.set_mode("curve")
    engine.hw.faults.ipmi_fail_next_n = 3
    for _ in range(4):
        await engine._tick()
    assert engine.commanded_pcts is None
    assert "ipmi_failure" in engine.status_dict()["safety"]
