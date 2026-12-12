"""Regression tests for safety-critical fixes."""

from __future__ import annotations

import asyncio
import time
import pytest

from fancontrol.codes import MODE_CODES
from fancontrol.collector import Collector
from fancontrol.config import HardwareConfig, SafetyConfig
from fancontrol.hardware.base import FanReading, PartialSnapshot, SensorSnapshot, SocketReading
from fancontrol.hardware.ipmi import IpmiBackend
from fancontrol.hardware.mock import MockBackend
from fancontrol.model.acoustics import combined_noise_db
from fancontrol.safety import SafetyFlag, SafetyMonitor


def test_collector_clears_temp_on_failed_read():
    """Frozen temp_c must not survive a failed read (item 1)."""
    snap = SensorSnapshot(
        ts=time.time(),
        sockets=[SocketReading(socket=0, temp_c=99.0, temp_ts=100.0)],
    )
    Collector._merge_sockets(
        snap,
        [SocketReading(socket=0, temp_c=None)],
    )
    assert snap.sockets[0].temp_c is None
    assert snap.sockets[0].temp_ts == 100.0


@pytest.mark.asyncio
async def test_stale_after_temp_cleared_and_aged():
    """Safety trips when temp_ts is too old even if merge kept age (item 1)."""
    mon = SafetyMonitor(SafetyConfig(stale_after_s=10))
    now = time.time()
    snap = SensorSnapshot(
        ts=now,
        sockets=[SocketReading(socket=0, temp_c=None, temp_ts=now - 30)],
        fans=[FanReading(rpm=4000) for _ in range(6)],
        fans_ts=now,
    )
    d = await mon.evaluate(
        snap, ipmi_failures=0, commanded_pcts=[30] * 6, emergency_ui_active=False, now=now
    )
    assert SafetyFlag.STALE in mon.state.flags
    assert d.force_idrac_auto


@pytest.mark.asyncio
async def test_stale_immediate_when_no_temp_and_no_ts():
    snap = SensorSnapshot(
        ts=time.time(),
        sockets=[SocketReading(socket=0, temp_c=None, temp_ts=None)],
        fans_ts=time.time(),
        fans=[FanReading(rpm=3000)] * 6,
    )
    mon = SafetyMonitor(SafetyConfig(stale_after_s=10))
    d = await mon.evaluate(snap, ipmi_failures=0, commanded_pcts=[25] * 6, emergency_ui_active=False)
    assert d.force_idrac_auto


@pytest.mark.asyncio
async def test_zero_rpm_without_fresh_fan_data_no_fan_fail():
    """Failed fan SDR must not trip fan failure on stale/zero RPM (item 2)."""
    mon = SafetyMonitor(SafetyConfig(stale_after_s=10))
    now = time.time()
    snap = SensorSnapshot(
        ts=now,
        sockets=[
            SocketReading(socket=0, temp_c=50.0, temp_ts=now),
            SocketReading(socket=1, temp_c=48.0, temp_ts=now),
        ],
        fans=[FanReading(rpm=0) for _ in range(6)],
        fans_ts=None,
    )
    d = await mon.evaluate(
        snap, ipmi_failures=0, commanded_pcts=[30] * 6, emergency_ui_active=False, now=now
    )
    assert SafetyFlag.FAN_FAILURE not in mon.state.flags
    # Manual + stale fan telemetry -> IPMI failure path
    assert d.force_idrac_auto
    assert SafetyFlag.IPMI_FAILURE in mon.state.flags


def test_ipmi_parse_fans_empty_on_failure():
    backend = IpmiBackend(HardwareConfig())
    assert backend._parse_fans("") == []
    assert backend._parse_fans("not a fan line") == []


@pytest.mark.asyncio
async def test_stale_fan_data_trips_ipmi_auto_under_manual():
    mon = SafetyMonitor(SafetyConfig(stale_after_s=5, fan_stale_after_s=30))
    now = time.time()
    snap = SensorSnapshot(
        ts=now,
        sockets=[SocketReading(socket=0, temp_c=55.0, temp_ts=now)],
        fans=[FanReading(rpm=4000)] * 6,
        fans_ts=now - 40,
    )
    d = await mon.evaluate(
        snap, ipmi_failures=0, commanded_pcts=[40] * 6, emergency_ui_active=False, now=now
    )
    assert SafetyFlag.IPMI_FAILURE in mon.state.flags
    assert d.force_idrac_auto


def test_restore_auto_sync_idempotent():
    hw = MockBackend(HardwareConfig())
    hw.restore_auto_sync()
    hw.restore_auto_sync()
    assert hw._sync_auto_restored


def test_coretemp_per_hwmon_socket(tmp_path):
    """Each coretemp hwmon dir maps to one package socket (item 4)."""
    h0 = tmp_path / "hwmon0"
    h0.mkdir()
    (h0 / "name").write_text("coretemp\n")
    (h0 / "temp1_label").write_text("Package id 0\n")
    (h0 / "temp1_input").write_text("45000\n")
    (h0 / "temp2_label").write_text("Core 0\n")
    (h0 / "temp2_input").write_text("47000\n")

    h1 = tmp_path / "hwmon1"
    h1.mkdir()
    (h1 / "name").write_text("coretemp\n")
    (h1 / "temp1_label").write_text("Package id 1\n")
    (h1 / "temp1_input").write_text("55000\n")
    (h1 / "temp2_label").write_text("Core 0\n")
    (h1 / "temp2_input").write_text("60000\n")

    backend = IpmiBackend(
        HardwareConfig(socket_count=2),
        sysfs_hwmon_root=tmp_path,
        sysfs_cpu_root=tmp_path / "cpu",
    )
    backend._discover_coretemp()
    socks = backend._read_coretemps()
    assert socks[0].temp_c == 45.0
    assert socks[0].core_max_c == 47.0
    assert socks[1].temp_c == 55.0
    assert socks[1].core_max_c == 60.0


@pytest.mark.asyncio
async def test_ipmi_reasserts_manual_mode(monkeypatch):
    """If the BMC is switched to auto behind our back, manual mode is re-asserted
    within 30 s and the speed re-sent (otherwise speed commands are ignored)."""
    import fancontrol.hardware.ipmi as ipmi_mod

    backend = IpmiBackend(HardwareConfig())
    backend.fan_control_supported = True
    calls: list[str] = []

    async def mode(*, auto: bool) -> None:
        calls.append("auto" if auto else "manual")

    async def set_all(pct: int) -> None:
        calls.append(f"set{pct}")

    monkeypatch.setattr(backend, "_raw_fan_mode", mode)
    monkeypatch.setattr(backend, "_raw_set_all", set_all)
    clock = [1000.0]
    monkeypatch.setattr(ipmi_mod.time, "time", lambda: clock[0])

    from fancontrol.hardware.base import FanCommand
    await backend.apply_command(FanCommand(kind="global_pct", global_pct=30))
    assert calls == ["manual", "set30"]
    clock[0] += 10
    await backend.apply_command(FanCommand(kind="global_pct", global_pct=30))
    assert calls == ["manual", "set30"]  # nothing new within 30 s
    clock[0] += 25
    await backend.apply_command(FanCommand(kind="global_pct", global_pct=30))
    assert calls == ["manual", "set30", "manual", "set30"]


def test_port_check_detects_busy_port():
    import socket

    from fancontrol.__main__ import _port_free

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        s.listen(1)
        port = s.getsockname()[1]
        assert not _port_free("127.0.0.1", port)
    assert _port_free("127.0.0.1", port)


def test_mode_codes_stable():
    assert MODE_CODES["curve"] == 1
    assert MODE_CODES["idrac_auto"] == 0


def test_noise_db_readable_range():
    fans = [FanReading(rpm=3000) for _ in range(6)]
    db = combined_noise_db(fans)
    assert 30 < db < 80


@pytest.mark.asyncio
async def test_safety_events_only_on_transition():
    inserts: list[str] = []

    class Store:
        async def insert_event(self, level, source, message, data=None):
            inserts.append(message)

    mon = SafetyMonitor(SafetyConfig(), Store())  # type: ignore[arg-type]
    now = time.time()
    snap = lambda: SensorSnapshot(
        ts=now,
        sockets=[
            SocketReading(socket=0, temp_c=76.0, temp_ts=now),
            SocketReading(socket=1, temp_c=70.0, temp_ts=now),
        ],
        fans=[FanReading(rpm=4000)] * 6,
        fans_ts=now,
    )
    await mon.evaluate(snap(), ipmi_failures=0, commanded_pcts=[30] * 6, emergency_ui_active=False, now=now)
    await mon.evaluate(snap(), ipmi_failures=0, commanded_pcts=[30] * 6, emergency_ui_active=False, now=now)
    assert len(inserts) == 1


@pytest.mark.asyncio
async def test_alerts_on_safety_transition(engine):
    sent: list[str] = []

    async def fake_send(kind, message, data=None):
        sent.append(kind)

    engine.alerts._url = "http://example.invalid/hook"
    engine.alerts.send = fake_send  # type: ignore[method-assign]
    engine.safety.state.active_trip = None
    engine.safety.state.latched_auto = False
    now = time.time()
    engine.collector.state.latest = SensorSnapshot(
        ts=now,
        sockets=[
            SocketReading(socket=0, temp_c=76.0, temp_ts=now),
            SocketReading(socket=1, temp_c=70.0, temp_ts=now),
        ],
        fans=[FanReading(rpm=4000)] * 6,
        fans_ts=now,
    )
    await engine._tick()
    await asyncio.sleep(0.05)
    assert "safety" in sent

@pytest.mark.asyncio
async def test_history_logged_every_persist_s_not_every_tick(temp_db):
    """Control ticks every 2 s, but history is stored only every storage.persist_s."""
    import dataclasses

    from fancontrol.config import AppConfig, StorageConfig
    from fancontrol.engine import Engine
    from fancontrol.storage import Storage

    cfg = AppConfig(storage=StorageConfig(path=temp_db, persist_s=10))
    hw = MockBackend(cfg.hardware)
    eng = Engine(cfg, hw, Storage(temp_db), Collector(hw, cfg.intervals))
    stored: list[float] = []

    async def capture(rows):
        stored.append(rows[0][0])

    eng.storage.enqueue_samples = capture  # type: ignore[method-assign]
    base = eng._build_context()
    for k in range(30):  # 60 s of 2 s ticks
        await eng._persist_samples(dataclasses.replace(base, now=1000.0 + 2 * k))
    assert stored == [1000.0, 1010.0, 1020.0, 1030.0, 1040.0, 1050.0]
    # A backwards clock jump must not stop logging until the clock catches up.
    await eng._persist_samples(dataclasses.replace(base, now=500.0))
    assert stored[-1] == 500.0


@pytest.mark.asyncio
async def test_queries_include_rows_not_yet_flushed(temp_db):
    """With a 30 s batch commit, history/scatter must still return the newest rows."""
    from fancontrol.storage import Storage

    st = Storage(temp_db, flush_s=300)
    await st.start()
    try:
        now = time.time()
        await st.enqueue_samples([(now, "cpu0_temp", 50.0), (now, "fan0_rpm", 3000.0)])
        hist = await st.query_history(["cpu0_temp"], now - 60, now + 1, res="raw")
        assert [p.value for p in hist[0].points] == [50.0]
        assert await st.query_scatter(["cpu0_temp", "fan0_rpm"], now - 60, now + 1) == [[50.0, 3000.0]]
    finally:
        await st.stop()
