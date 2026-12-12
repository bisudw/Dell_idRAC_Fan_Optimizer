"""Safety rule coverage."""

from __future__ import annotations

import time

import pytest

from fancontrol.config import SafetyConfig
from fancontrol.hardware.base import FanReading, SensorSnapshot, SocketReading
from fancontrol.safety import SafetyFlag, SafetyMonitor


def _snap(temp0: float | None = 50.0, temp1: float | None = 48.0, ts: float | None = None) -> SensorSnapshot:
    ts = ts or time.time()
    socks = [
        SocketReading(socket=0, temp_c=temp0, temp_ts=ts if temp0 is not None else None),
        SocketReading(socket=1, temp_c=temp1, temp_ts=ts if temp1 is not None else None),
    ]
    fans = [FanReading(rpm=4000) for _ in range(6)]
    return SensorSnapshot(ts=ts, sockets=socks, fans=fans, fans_ts=ts)


@pytest.mark.asyncio
async def test_auto_at_trips_idrac_auto():
    mon = SafetyMonitor(SafetyConfig())
    d = await mon.evaluate(_snap(76, 70), ipmi_failures=0, commanded_pcts=[30] * 6, emergency_ui_active=False)
    assert d.force_idrac_auto
    assert SafetyFlag.AUTO_TEMP in mon.state.flags


@pytest.mark.asyncio
async def test_back_at_hysteresis():
    mon = SafetyMonitor(SafetyConfig())
    await mon.evaluate(_snap(76, 70), ipmi_failures=0, commanded_pcts=[30] * 6, emergency_ui_active=False)
    d = await mon.evaluate(_snap(70, 69), ipmi_failures=0, commanded_pcts=[30] * 6, emergency_ui_active=False)
    assert d.force_idrac_auto
    d2 = await mon.evaluate(_snap(67, 66), ipmi_failures=0, commanded_pcts=[30] * 6, emergency_ui_active=False)
    assert not d2.force_idrac_auto
    assert mon.state.ease_from_auto_pct == 35


@pytest.mark.asyncio
async def test_emergency_temp():
    mon = SafetyMonitor(SafetyConfig())
    d = await mon.evaluate(_snap(86, 80), ipmi_failures=0, commanded_pcts=[30] * 6, emergency_ui_active=False)
    assert d.force_emergency
    assert d.command and d.command.global_pct == 100


@pytest.mark.asyncio
async def test_stale_data():
    mon = SafetyMonitor(SafetyConfig(stale_after_s=10))
    old = time.time() - 20
    snap = SensorSnapshot(
        ts=old,
        sockets=[
            SocketReading(socket=0, temp_c=None, temp_ts=old),
            SocketReading(socket=1, temp_c=None, temp_ts=old),
        ],
        fans_ts=time.time(),
        fans=[FanReading(rpm=4000)] * 6,
    )
    d = await mon.evaluate(
        snap,
        ipmi_failures=0,
        commanded_pcts=None,
        emergency_ui_active=False,
        now=time.time(),
    )
    assert SafetyFlag.STALE in mon.state.flags
    assert d.force_idrac_auto


@pytest.mark.asyncio
async def test_ipmi_failures():
    mon = SafetyMonitor(SafetyConfig())
    d = await mon.evaluate(_snap(), ipmi_failures=3, commanded_pcts=[30] * 6, emergency_ui_active=False)
    assert SafetyFlag.IPMI_FAILURE in mon.state.flags
    assert d.force_idrac_auto


@pytest.mark.asyncio
async def test_fan_failure():
    mon = SafetyMonitor(SafetyConfig())
    snap = _snap()
    snap.fans[0] = FanReading(rpm=0)
    now = time.time()
    # First evaluation starts timer
    await mon.evaluate(snap, ipmi_failures=0, commanded_pcts=[25] * 6, emergency_ui_active=False, now=now)
    snap.fans_ts = now + 11
    for s in snap.sockets:
        s.temp_ts = now + 11
    d = await mon.evaluate(
        snap, ipmi_failures=0, commanded_pcts=[25] * 6, emergency_ui_active=False, now=now + 11
    )
    assert SafetyFlag.FAN_FAILURE in mon.state.flags
    assert d.command and d.command.fan_pcts is not None


def test_slew_up_down():
    mon = SafetyMonitor(SafetyConfig(up_step=5, down_step=3, min_pct=15))
    mon.state.current_slew_pct = 25
    assert mon.apply_slew(40) == 30
    assert mon.apply_slew(40) == 35
    mon.state.current_slew_pct = 40
    assert mon.apply_slew(20) == 37
    assert mon.apply_slew(10) == max(15, 34)