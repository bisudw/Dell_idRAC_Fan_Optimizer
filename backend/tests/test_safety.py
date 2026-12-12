"""Safety rule coverage: every rule, its priority, latching and recovery."""

from __future__ import annotations

import time

import pytest

from fancontrol.config import AppConfig, CurveConfig, RuntimeOverrides, SafetyConfig
from fancontrol.hardware.base import FanCommand, FanReading, SensorSnapshot, SocketReading
from fancontrol.safety import EASE_FROM_AUTO_PCT, SafetyFlag, SafetyMonitor, SlewLimiter

NOW = 1_000_000.0


def _snap(t0: float | None = 50.0, t1: float | None = 48.0, *, now: float = NOW,
          rpm: int = 4000, fans_ts: float | None = None) -> SensorSnapshot:
    socks = [
        SocketReading(socket=0, temp_c=t0, temp_ts=now if t0 is not None else None),
        SocketReading(socket=1, temp_c=t1, temp_ts=now if t1 is not None else None),
    ]
    return SensorSnapshot(ts=now, sockets=socks, fans=[FanReading(rpm=rpm) for _ in range(6)],
                          fans_ts=now if fans_ts is None else fans_ts)


async def _eval(mon: SafetyMonitor, snap: SensorSnapshot, *, now: float = NOW, cmd=(30,) * 6,
                ipmi: int = 0, emergency: bool = False):
    return await mon.evaluate(snap, ipmi_failures=ipmi, commanded_pcts=list(cmd) if cmd else None,
                              emergency_ui_active=emergency, now=now)


@pytest.mark.asyncio
async def test_normal_passes_through():
    mon = SafetyMonitor(SafetyConfig())
    d = await _eval(mon, _snap())
    assert not d.skip_mode and d.command is None
    assert mon.state.flags == {SafetyFlag.OK}


@pytest.mark.asyncio
async def test_auto_at_and_back_at_hysteresis():
    mon = SafetyMonitor(SafetyConfig(auto_at=75, back_at=68))
    assert (await _eval(mon, _snap(75, 60))).force_idrac_auto
    # Between back_at and auto_at: stays latched in auto.
    assert (await _eval(mon, _snap(70, 60))).force_idrac_auto
    assert (await _eval(mon, _snap(68.5, 60))).force_idrac_auto
    # At/below back_at: released.
    d = await _eval(mon, _snap(68, 60))
    assert not d.skip_mode
    assert d.cleared_trip == SafetyFlag.AUTO_TEMP


@pytest.mark.asyncio
async def test_emergency_temp_beats_auto():
    mon = SafetyMonitor(SafetyConfig())
    d = await _eval(mon, _snap(86, 80))
    assert d.force_emergency and d.command == FanCommand(kind="global_pct", global_pct=100)
    assert SafetyFlag.OK not in mon.state.flags


@pytest.mark.asyncio
async def test_ui_emergency():
    mon = SafetyMonitor(SafetyConfig())
    d = await _eval(mon, _snap(40, 40), emergency=True)
    assert d.force_emergency and d.command.global_pct == 100


@pytest.mark.asyncio
async def test_stale_temp_trips_auto_even_with_cached_value():
    mon = SafetyMonitor(SafetyConfig(stale_after_s=10))
    snap = _snap(50, 50, now=NOW - 30)
    snap.fans_ts = NOW
    d = await _eval(mon, snap, now=NOW)
    assert d.force_idrac_auto and SafetyFlag.STALE in mon.state.flags


@pytest.mark.asyncio
async def test_missing_temp_trips_auto():
    mon = SafetyMonitor(SafetyConfig())
    d = await _eval(mon, _snap(None, None))
    assert d.force_idrac_auto and SafetyFlag.STALE in mon.state.flags


@pytest.mark.asyncio
async def test_one_socket_missing_still_controls_on_other():
    mon = SafetyMonitor(SafetyConfig())
    d = await _eval(mon, _snap(55, None))
    assert not d.skip_mode


@pytest.mark.asyncio
async def test_ipmi_failures_latch_prevents_flapping():
    mon = SafetyMonitor(SafetyConfig(ipmi_retry_s=60))
    assert (await _eval(mon, _snap(), ipmi=3)).force_idrac_auto
    # Restoring auto reset the backend counter; the latch must still hold.
    assert (await _eval(mon, _snap(), now=NOW + 30, ipmi=0)).force_idrac_auto
    assert not (await _eval(mon, _snap(now=NOW + 61), now=NOW + 61, ipmi=0)).skip_mode


@pytest.mark.asyncio
async def test_stale_fans_under_manual_trips_auto():
    mon = SafetyMonitor(SafetyConfig(fan_stale_after_s=30))
    d = await _eval(mon, _snap(fans_ts=NOW - 31))
    assert d.force_idrac_auto and SafetyFlag.IPMI_FAILURE in mon.state.flags


@pytest.mark.asyncio
async def test_single_missed_fan_read_tolerated():
    mon = SafetyMonitor(SafetyConfig(fan_stale_after_s=30))
    assert not (await _eval(mon, _snap(fans_ts=NOW - 12))).skip_mode


@pytest.mark.asyncio
async def test_stale_fans_ignored_under_idrac():
    mon = SafetyMonitor(SafetyConfig())
    assert not (await _eval(mon, _snap(fans_ts=NOW - 999), cmd=None)).skip_mode


@pytest.mark.asyncio
async def test_fan_failure_after_hold_time():
    mon = SafetyMonitor(SafetyConfig())
    snap = _snap()
    snap.fans[2] = FanReading(rpm=0)
    assert not (await _eval(mon, snap)).skip_mode  # timer starts
    later = _snap(now=NOW + 10)
    later.fans[2] = FanReading(rpm=0)
    d = await _eval(mon, later, now=NOW + 10)
    assert SafetyFlag.FAN_FAILURE in mon.state.flags
    assert d.command.fan_pcts == [100] * 6
    # Recovered fan clears the trip.
    d2 = await _eval(mon, _snap(now=NOW + 12), now=NOW + 12)
    assert not d2.skip_mode and d2.cleared_trip == SafetyFlag.FAN_FAILURE


@pytest.mark.asyncio
async def test_low_command_zero_rpm_is_not_failure():
    mon = SafetyMonitor(SafetyConfig())
    snap = _snap(rpm=0)
    await _eval(mon, snap, cmd=(15,) * 6)
    d = await _eval(mon, _snap(now=NOW + 20, rpm=0), now=NOW + 20, cmd=(15,) * 6)
    assert SafetyFlag.FAN_FAILURE not in mon.state.flags and not d.skip_mode


@pytest.mark.asyncio
async def test_events_only_on_transition():
    inserts: list[str] = []

    class Store:
        async def insert_event(self, level, source, message, data=None):
            inserts.append(message)

    mon = SafetyMonitor(SafetyConfig(), Store())  # type: ignore[arg-type]
    for _ in range(5):
        await _eval(mon, _snap(80, 70))
    assert len(inserts) == 1


# --------------------------------------------------------------------- slew
def test_slew_limits_and_floor():
    s = SlewLimiter(SafetyConfig(up_step=5, down_step=3, min_pct=15), 6)
    s.current = [25] * 6
    assert s.step(FanCommand(kind="global_pct", global_pct=40)).global_pct == 30
    assert s.step(FanCommand(kind="global_pct", global_pct=40)).global_pct == 35
    s.current = [40] * 6
    assert s.step(FanCommand(kind="global_pct", global_pct=0)).global_pct == 37
    s.current = [16] * 6
    assert s.step(FanCommand(kind="global_pct", global_pct=0)).global_pct == 15


def test_slew_eases_from_auto():
    s = SlewLimiter(SafetyConfig(), 6)
    s.note_applied(FanCommand(kind="idrac_auto"))
    out = s.step(FanCommand(kind="global_pct", global_pct=18))
    assert out.global_pct == EASE_FROM_AUTO_PCT - 3


def test_slew_ramps_down_after_emergency():
    s = SlewLimiter(SafetyConfig(), 6)
    s.note_applied(FanCommand(kind="global_pct", global_pct=100))
    assert s.step(FanCommand(kind="global_pct", global_pct=20)).global_pct == 97


def test_slew_per_fan():
    s = SlewLimiter(SafetyConfig(), 3)
    s.current = [30, 30, 30]
    out = s.step(FanCommand(kind="per_fan", fan_pcts=[50, 30, 10]))
    assert out.fan_pcts == [35, 30, 27]


# --------------------------------------------------------------- validation
@pytest.mark.parametrize("points", ["", "45:18", "45:18 40:20", "45:18 55:10", "45:18 55:120", "a:b c:d"])
def test_bad_curves_rejected(points):
    with pytest.raises(ValueError):
        CurveConfig(points=points)


def test_threshold_order_enforced():
    with pytest.raises(ValueError):
        SafetyConfig(auto_at=75, back_at=80)
    with pytest.raises(ValueError):
        SafetyConfig(auto_at=80, emergency_at=78)


def test_overrides_validated_against_base():
    base = AppConfig()
    with pytest.raises(ValueError):
        RuntimeOverrides(safety={"min_pct": 0}).apply(base)
    with pytest.raises(ValueError):
        RuntimeOverrides(safety={"bogus": 1}).apply(base)
    cfg = RuntimeOverrides(safety={"min_pct": 20}).apply(base)
    assert cfg.safety.min_pct == 20 and cfg.safety.auto_at == base.safety.auto_at
