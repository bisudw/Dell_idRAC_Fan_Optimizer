"""Engine integration: manual timeout, exit auto restore."""

from __future__ import annotations

import time

import pytest

from fancontrol.config import ManualConfig
from fancontrol.hardware.base import FanCommand


@pytest.mark.asyncio
async def test_manual_timeout_reverts(engine):
    engine.config.manual = ManualConfig(timeout_min=0)
    engine.manual.started_ts = time.time() - 120
    engine._effective_mode = "manual"
    await engine._tick()
    assert engine._effective_mode == "curve"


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
async def test_optimized_mode_fallback(engine):
    await engine.set_mode("optimized")
    assert engine._effective_mode == "curve"