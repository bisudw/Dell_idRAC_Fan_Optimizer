"""Control engine: collector snapshot -> mode -> safety -> hardware."""

from __future__ import annotations

import asyncio
import atexit
import logging
import signal
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from fancontrol.alerts import AlertDispatcher
from fancontrol.codes import MODE_CODES, SAFETY_CODES, safety_code_from_flags
from fancontrol.collector import Collector
from fancontrol.config import AppConfig, RuntimeOverrides
from fancontrol.hardware.base import FanCommand, HardwareBackend, SensorSnapshot
from fancontrol.model.acoustics import combined_noise_db
from fancontrol.modes.base import ControlMode, EngineContext, ModeName
from fancontrol.modes.curve import CurveMode
from fancontrol.modes.emergency import EmergencyMode
from fancontrol.modes.idrac_auto import IdracAutoMode
from fancontrol.modes.learn import LearnMode
from fancontrol.modes.manual import ManualMode
from fancontrol.modes.optimized import OptimizedMode
from fancontrol.safety import SafetyDecision, SafetyFlag, SafetyMonitor
from fancontrol.storage import Storage

logger = logging.getLogger(__name__)


@dataclass
class TickBroadcast:
    """Latest tick payload for WebSocket consumers."""

    payload: dict[str, Any] = field(default_factory=dict)
    listeners: list[asyncio.Queue[dict[str, Any]]] = field(default_factory=list)


class Engine:
    """Orchestrates control loop and mode switching."""

    def __init__(
        self,
        config: AppConfig,
        hw: HardwareBackend,
        storage: Storage,
        collector: Collector,
    ) -> None:
        self.config = config
        self.hw = hw
        self.storage = storage
        self.collector = collector
        self.safety = SafetyMonitor(config.safety, storage)
        self.alerts = AlertDispatcher(config.alerts.webhook_url)
        self.broadcast = TickBroadcast()
        self._auto_restored = False
        self._prev_ipmi_failures = 0

        self._modes: dict[ModeName, ControlMode] = {
            "idrac_auto": IdracAutoMode(),
            "curve": CurveMode(),
            "manual": ManualMode(),
            "emergency": EmergencyMode(),
            "learn": LearnMode(),
            "optimized": OptimizedMode(),
        }
        self.manual: ManualMode = self._modes["manual"]  # type: ignore[assignment]
        self.emergency: EmergencyMode = self._modes["emergency"]  # type: ignore[assignment]

        self._requested_mode: ModeName = config.startup.mode
        self._effective_mode: ModeName = "curve"
        self._last_commanded_pcts: list[int] | None = None
        self._control_task: asyncio.Task[None] | None = None
        self._broadcast_task: asyncio.Task[None] | None = None
        self._stop = asyncio.Event()
        self._status_note: str | None = None
        self._shutdown_hooks_installed = False
        self._hw_ref = hw

    def subscribe_events(self) -> asyncio.Queue[dict[str, Any]]:
        q: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=100)
        self.broadcast.listeners.append(q)
        return q

    async def start(self) -> None:
        await self.hw.startup()
        self._install_exit_hooks()
        await self.collector.start()
        await self.storage.start()
        await self._load_runtime_settings()
        await self.set_mode(self._requested_mode)
        self._stop.clear()
        self._control_task = asyncio.create_task(self._control_loop(), name="engine-control")
        self._broadcast_task = asyncio.create_task(self._broadcast_loop(), name="engine-ws-broadcast")

    async def stop(self) -> None:
        self._stop.set()
        for t in (self._control_task, self._broadcast_task):
            if t:
                t.cancel()
        await asyncio.gather(
            *[t for t in (self._control_task, self._broadcast_task) if t],
            return_exceptions=True,
        )
        await self._restore_auto_safe()
        await self.collector.stop()
        await self.storage.stop()
        await self.hw.shutdown()

    def _install_exit_hooks(self) -> None:
        if self._shutdown_hooks_installed:
            return
        self._shutdown_hooks_installed = True
        atexit.register(self._atexit_restore_auto)

    def _atexit_restore_auto(self) -> None:
        """Best-effort sync restore if asyncio lifespan never runs."""
        if self._auto_restored:
            return
        try:
            self._hw_ref.restore_auto_sync()
        except Exception:
            logger.exception("atexit sync restore failed")

    async def _restore_auto_safe(self) -> None:
        if self._auto_restored:
            return
        self._auto_restored = True
        try:
            await self.hw.apply_command(FanCommand(kind="idrac_auto"))
            await self.storage.insert_event("info", "engine", "Exit -> iDRAC auto restored")
        except Exception:
            logger.exception("failed to restore iDRAC auto on exit")
            self.hw.restore_auto_sync()

    async def _load_runtime_settings(self) -> None:
        raw = await self.storage.get_all_settings()
        if raw.get("overrides"):
            ov = RuntimeOverrides.model_validate(raw["overrides"])
            self.config = ov.apply(self.config)
            self.safety.update_config(self.config.safety)

    async def set_mode(self, mode: ModeName, params: dict | None = None) -> None:
        """Switch active control mode; fall back when Learn/Optimized unavailable."""
        params = params or {}
        if mode in ("learn", "optimized"):
            m = self._modes[mode]
            if not getattr(m, "available", False):
                self._status_note = f"{mode} not yet available; using curve"
                mode = "curve"
        if mode == "manual":
            if "global_pct" in params:
                self.manual.set_global(int(params["global_pct"]))
            if "fans" in params:
                self.manual.set_fans([int(x) for x in params["fans"]])
            self.manual.previous_mode = self._effective_mode if self._effective_mode != "manual" else "curve"
        if self._effective_mode != mode:
            self._modes[self._effective_mode].on_exit()
            self._effective_mode = mode
            ctx = await self._build_context()
            self._modes[mode].on_enter(ctx)
        self._requested_mode = mode
        await self.storage.insert_event("info", "mode", f"Mode -> {mode}", params or None)
        self._push_event("mode", f"Mode -> {mode}", params)

    def _push_event(self, source: str, message: str, data: dict | None = None) -> None:
        import time as _time

        msg = {"type": "event", "ts": _time.time(), "source": source, "message": message, "data": data}
        for q in self.broadcast.listeners:
            try:
                q.put_nowait(msg)
            except asyncio.QueueFull:
                pass

    async def set_emergency(self, active: bool) -> None:
        if active:
            await self.set_mode("emergency")
            self.emergency.active = True
            self._fire_alert("emergency", "Emergency cool activated", None)
        else:
            self.emergency.active = False
            await self.set_mode("curve")

    async def apply_manual(self, global_pct: int | None = None, fans: list[int] | None = None) -> None:
        if fans is not None:
            self.manual.set_fans(fans)
        elif global_pct is not None:
            self.manual.set_global(global_pct)
        if self._effective_mode != "manual":
            await self.set_mode("manual")

    async def _control_loop(self) -> None:
        interval = self.config.intervals.control_s
        while not self._stop.is_set():
            t0 = time.perf_counter()
            try:
                await self._tick()
            except Exception:
                logger.exception("control tick failed")
            elapsed = time.perf_counter() - t0
            delay = max(0.0, interval - elapsed)
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=delay)
            except TimeoutError:
                pass

    async def _broadcast_loop(self) -> None:
        """Push WebSocket tick payload every 1s even between control ticks."""
        while not self._stop.is_set():
            try:
                ctx = await self._build_context()
                payload = self._build_tick_payload(ctx, SafetyDecision(), FanCommand(kind="noop"))
                self.broadcast.payload = payload
                for q in self.broadcast.listeners:
                    try:
                        q.put_nowait({"type": "tick", **payload})
                    except asyncio.QueueFull:
                        pass
            except Exception:
                logger.exception("broadcast tick failed")
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=1.0)
            except TimeoutError:
                pass

    async def _tick(self) -> None:
        ctx = await self._build_context()
        # Manual timeout revert
        if self._effective_mode == "manual" and self.manual.timed_out(ctx):
            await self.storage.insert_event("info", "manual", "Manual timeout -> previous mode")
            await self.set_mode(self.manual.previous_mode)

        emergency_ui = self.emergency.active or self._effective_mode == "emergency"
        safety_dec = await self.safety.evaluate(
            ctx.snap,
            ipmi_failures=self.hw.consecutive_fan_cmd_failures,
            commanded_pcts=self._last_commanded_pcts,
            emergency_ui_active=emergency_ui,
        )
        cmd = await self._resolve_command(ctx, safety_dec, emergency_ui)
        try:
            await self.hw.apply_command(cmd)
        except Exception as e:
            await self.storage.insert_event("error", "hardware", f"Fan command failed: {e}")
            safety_dec = await self.safety.evaluate(
                ctx.snap,
                ipmi_failures=self.hw.consecutive_fan_cmd_failures,
                commanded_pcts=self._last_commanded_pcts,
                emergency_ui_active=emergency_ui,
            )
            if safety_dec.command:
                await self.hw.apply_command(safety_dec.command)

        await self._persist_samples(ctx, cmd)
        payload = self._build_tick_payload(ctx, safety_dec, cmd)
        self.broadcast.payload = payload
        for q in self.broadcast.listeners:
            try:
                q.put_nowait({"type": "tick", **payload})
            except asyncio.QueueFull:
                pass

    async def _resolve_command(
        self, ctx: EngineContext, safety_dec: SafetyDecision, emergency_ui: bool
    ) -> FanCommand:
        if safety_dec.skip_mode and safety_dec.command:
            self._notify_safety(safety_dec)
            self._track_command(safety_dec.command)
            return safety_dec.command

        mode = self._modes[self._effective_mode]
        mode_dec = mode.decide(ctx)
        cmd = mode_dec.command

        if not safety_dec.force_emergency and not safety_dec.force_idrac_auto:
            if cmd.kind == "global_pct" and cmd.global_pct is not None:
                pct = self.safety.apply_slew(cmd.global_pct)
                cmd = FanCommand(kind="global_pct", global_pct=pct)
            elif cmd.kind == "per_fan" and cmd.fan_pcts:
                pcts = self.safety.apply_slew_list(cmd.fan_pcts)
                cmd = FanCommand(kind="per_fan", fan_pcts=pcts)

        if safety_dec.command and (safety_dec.force_idrac_auto or safety_dec.force_emergency):
            cmd = safety_dec.command

        self._notify_safety(safety_dec)
        self._track_command(cmd)
        return cmd

    def _notify_safety(self, safety_dec: SafetyDecision) -> None:
        if safety_dec.event_message and safety_dec.new_trip:
            self._push_event("safety", safety_dec.event_message)
            self._fire_alert(
                "safety",
                safety_dec.event_message,
                {"flags": [f.value for f in self.safety.state.flags if f != SafetyFlag.OK]},
            )
        ipmi_fail = self.hw.consecutive_fan_cmd_failures
        if ipmi_fail >= 3 and self._prev_ipmi_failures < 3:
            self._fire_alert(
                "ipmi",
                f"IPMI fan command failures reached {ipmi_fail}",
                {"failures": ipmi_fail},
            )
        self._prev_ipmi_failures = ipmi_fail

    def _fire_alert(self, kind: str, message: str, data: dict | None) -> None:
        if not self.alerts.enabled:
            return

        async def _run() -> None:
            try:
                await asyncio.wait_for(self.alerts.send(kind, message, data), timeout=10.0)
            except Exception:
                logger.exception("alert dispatch failed")

        try:
            asyncio.get_running_loop().create_task(_run())
        except RuntimeError:
            pass

    def _track_command(self, cmd: FanCommand) -> None:
        if cmd.kind == "global_pct" and cmd.global_pct is not None:
            self._last_commanded_pcts = [cmd.global_pct] * self.hw.fan_count
        elif cmd.kind == "per_fan" and cmd.fan_pcts:
            self._last_commanded_pcts = list(cmd.fan_pcts)
        elif cmd.kind == "idrac_auto":
            self._last_commanded_pcts = None

    async def _build_context(self) -> EngineContext:
        async with self.collector.state.lock:
            latest = self.collector.state.latest
            snap = SensorSnapshot(
                ts=latest.ts,
                sockets=list(latest.sockets),
                inlet_temp=latest.inlet_temp,
                exhaust_temp=latest.exhaust_temp,
                fans=list(latest.fans),
                power_w=latest.power_w,
                fans_ts=latest.fans_ts,
                inlet_ts=latest.inlet_ts,
                exhaust_ts=latest.exhaust_ts,
                power_ts=latest.power_ts,
            )
        if len(snap.fans) < self.hw.fan_count:
            from fancontrol.hardware.base import FanReading

            snap.fans += [FanReading() for _ in range(self.hw.fan_count - len(snap.fans))]
        return EngineContext(
            snap=snap,
            safety=self.safety.state,
            config=self.config,
            active_mode_name=self._effective_mode,
            fan_count=self.hw.fan_count,
        )

    async def _persist_samples(self, ctx: EngineContext, cmd: FanCommand) -> None:
        ts = ctx.snap.ts
        rows: list[tuple[float, str, float]] = []
        for s in ctx.snap.sockets:
            if s.temp_c is not None:
                rows.append((ts, f"cpu{s.socket}_temp", s.temp_c))
            if s.core_max_c is not None:
                rows.append((ts, f"cpu{s.socket}_core_max", s.core_max_c))
            rows.append((ts, f"cpu{s.socket}_load", s.load_pct))
        if ctx.snap.inlet_temp is not None:
            rows.append((ts, "inlet_temp", ctx.snap.inlet_temp))
        if ctx.snap.exhaust_temp is not None:
            rows.append((ts, "exhaust_temp", ctx.snap.exhaust_temp))
        if ctx.snap.power_w is not None:
            rows.append((ts, "power_w", ctx.snap.power_w))
        for i, f in enumerate(ctx.snap.fans):
            rows.append((ts, f"fan{i}_rpm", float(f.rpm)))
        if self._last_commanded_pcts:
            for i, p in enumerate(self._last_commanded_pcts):
                rows.append((ts, f"fan{i}_cmd_pct", float(p)))
        rows.append((ts, "mode", float(MODE_CODES.get(self._effective_mode, -1))))
        sc = safety_code_from_flags(self.safety.state.flags)
        rows.append((ts, "safety_code", float(sc)))
        noise = combined_noise_db(ctx.snap.fans)
        rows.append((ts, "noise_db", noise))
        await self.storage.enqueue_samples(rows)

    def _stale_fields(self, snap: SensorSnapshot) -> list[str]:
        now = time.time()
        stale_s = self.config.safety.stale_after_s
        out: list[str] = []
        for s in snap.sockets:
            if s.temp_c is not None and s.temp_ts and (now - s.temp_ts) >= stale_s:
                out.append(f"cpu{s.socket}_temp")
        if snap.fans_ts is None or (now - snap.fans_ts) >= stale_s:
            out.append("fans")
        if snap.inlet_temp is not None and snap.inlet_ts and (now - snap.inlet_ts) >= stale_s:
            out.append("inlet")
        if snap.exhaust_temp is not None and snap.exhaust_ts and (now - snap.exhaust_ts) >= stale_s:
            out.append("exhaust")
        if snap.power_w is not None and snap.power_ts and (now - snap.power_ts) >= stale_s:
            out.append("power")
        return out

    def _build_tick_payload(
        self, ctx: EngineContext, safety_dec: SafetyDecision, cmd: FanCommand
    ) -> dict[str, Any]:
        flags = [f.value for f in self.safety.state.flags if f != SafetyFlag.OK]
        cpu = []
        for s in ctx.snap.sockets:
            cpu.append(
                {
                    "temp": s.temp_c,
                    "core_max": s.core_max_c,
                    "load": s.load_pct,
                    "target": None,
                    "pred": None,
                }
            )
        fans = []
        for i, f in enumerate(ctx.snap.fans):
            cmd_pct = None
            if self._last_commanded_pcts and i < len(self._last_commanded_pcts):
                cmd_pct = self._last_commanded_pcts[i]
            fans.append({"rpm": f.rpm, "cmd_pct": cmd_pct})
        stale = self._stale_fields(ctx.snap)
        return {
            "ts": ctx.snap.ts,
            "mode": self._effective_mode,
            "safety": flags or ["ok"],
            "cpu": cpu,
            "inlet": ctx.snap.inlet_temp,
            "exhaust": ctx.snap.exhaust_temp,
            "power_w": ctx.snap.power_w,
            "fans": fans,
            "noise_db": combined_noise_db(ctx.snap.fans),
            "stale": stale,
        }

    def status_dict(self) -> dict[str, Any]:
        snap = self.collector.state.latest
        return {
            "mode": self._effective_mode,
            "requested_mode": self._requested_mode,
            "note": self._status_note,
            "safety": [f.value for f in self.safety.state.flags if f != SafetyFlag.OK] or ["ok"],
            "mode_codes": MODE_CODES,
            "safety_codes": SAFETY_CODES,
            "fan_control_supported": self.hw.fan_control_supported,
            "is_mock": self.hw.is_mock,
            "readings": self._build_tick_payload(
                EngineContext(
                    snap=snap,
                    safety=self.safety.state,
                    config=self.config,
                    active_mode_name=self._effective_mode,
                    fan_count=self.hw.fan_count,
                ),
                SafetyDecision(),
                FanCommand(kind="noop"),
            ),
        }

    def install_signal_handlers(self, loop: asyncio.AbstractEventLoop) -> None:
        """SIGINT/SIGTERM -> graceful stop with auto restore."""

        def _handler() -> None:
            asyncio.create_task(self.stop())

        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, _handler)
            except NotImplementedError:
                # Windows
                signal.signal(sig, lambda *_: asyncio.create_task(self.stop()))