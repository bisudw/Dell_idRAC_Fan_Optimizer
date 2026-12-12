"""Control engine: collector snapshot -> safety -> mode -> slew -> hardware.

Tick flow (every `intervals.control_s`):
  1. Build an immutable context from the collector's latest snapshot.
  2. SafetyMonitor.evaluate(): may override everything (iDRAC auto / 100 %).
  3. Otherwise the active mode decides; SlewLimiter rate-limits and floors it.
  4. Apply to hardware. On a hardware error, re-run safety (the failure counter
     moved) and apply its override.
  5. Persist samples; the broadcast loop publishes the latest state at 1 Hz.

If the tick itself keeps raising (a bug, a bad setting), the engine hands the fans
to iDRAC auto instead of leaving them frozen at the last manual speed.
"""

from __future__ import annotations

import asyncio
import atexit
import logging
import time
from dataclasses import dataclass, field
from typing import Any

from fancontrol.alerts import AlertDispatcher
from fancontrol.codes import MODE_CODES, SAFETY_CODES, safety_code_from_flags
from fancontrol.collector import Collector
from fancontrol.config import AppConfig, RuntimeOverrides
from fancontrol.experiments import ExperimentRunner
from fancontrol.hardware.base import FanCommand, FanReading, HardwareBackend, SensorSnapshot
from fancontrol.model.acoustics import combined_noise_db
from fancontrol.model.contrib import ContribModel, contrib_keys, fit_contrib
from fancontrol.model.thermal import ThermalModel
from fancontrol.modes.base import ControlMode, EngineContext, ModeDecision, ModeName
from fancontrol.modes.curve import CurveMode
from fancontrol.modes.emergency import EmergencyMode
from fancontrol.modes.idrac_auto import IdracAutoMode
from fancontrol.modes.learn import LearnMode, LearnParams
from fancontrol.modes.manual import ManualMode
from fancontrol.modes.optimized import OptimizedMode
from fancontrol.safety import SafetyDecision, SafetyFlag, SafetyMonitor, SlewLimiter
from fancontrol.storage import Storage

logger = logging.getLogger(__name__)

# Consecutive failed control ticks before forcing iDRAC auto.
MAX_TICK_FAILURES = 2
# Fan contribution model: first fit shortly after start, then refit on fresh history.
# One fit of 7 days of 10 s samples takes a few CPU-seconds in a worker thread.
CONTRIB_FIRST_FIT_S = 60.0
CONTRIB_REFIT_S = 600.0


@dataclass
class TickBroadcast:
    """Latest tick payload plus WebSocket subscriber queues."""

    payload: dict[str, Any] = field(default_factory=dict)
    listeners: list[asyncio.Queue[dict[str, Any]]] = field(default_factory=list)


class Engine:
    """Orchestrates the control loop, mode switching and the live broadcast."""

    def __init__(
        self,
        config: AppConfig,
        hw: HardwareBackend,
        storage: Storage,
        collector: Collector,
    ) -> None:
        # File config is the base for dashboard overrides; overrides never stack.
        self.base_config = config
        self.config = config
        self.hw = hw
        self.storage = storage
        self.collector = collector
        self.safety = SafetyMonitor(config.safety, storage)
        self.slew = SlewLimiter(config.safety, hw.fan_count)
        self.alerts = AlertDispatcher(config.alerts.webhook_url)
        self.broadcast = TickBroadcast()
        self._last_persist: float | None = None  # wall time of the last stored sample set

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
        self.learn: LearnMode = self._modes["learn"]  # type: ignore[assignment]
        self.optimized: OptimizedMode = self._modes["optimized"]  # type: ignore[assignment]
        self.experiments = ExperimentRunner(self)
        self._learn_forced_load = False

        self._requested_mode: ModeName = config.startup.mode
        self._effective_mode: ModeName = "idrac_auto"
        self._mode_before_emergency: ModeName = "curve"
        self._status_note: str | None = None
        self._last_decision: ModeDecision | None = None
        self._tick_failures = 0
        self._prev_ipmi_failures = 0
        self._auto_restored = False
        self._started = False
        self._control_task: asyncio.Task[None] | None = None
        self._broadcast_task: asyncio.Task[None] | None = None
        self._contrib_task: asyncio.Task[None] | None = None
        self._contrib_lock = asyncio.Lock()
        self._contrib_cache: dict[str, Any] | None = None  # aligned history between refits
        self._stop = asyncio.Event()
        self._bg_tasks: set[asyncio.Task[Any]] = set()
        atexit.register(self._atexit_restore_auto)

    # ------------------------------------------------------------ properties
    @property
    def effective_mode(self) -> ModeName:
        return self._effective_mode

    @property
    def commanded_pcts(self) -> list[int] | None:
        """Speeds the fans are currently commanded to (None while iDRAC owns them)."""
        return self.slew.current

    def get_mode(self, name: ModeName) -> ControlMode:
        return self._modes[name]

    # ------------------------------------------------------------- lifecycle
    async def start(self) -> None:
        await self.storage.start()
        await self._load_runtime_settings()
        await self._load_active_model()
        await self.hw.startup()
        await self.collector.start()
        await self._wait_for_first_reading()
        await self.set_mode(self._requested_mode)
        self._stop.clear()
        self._started = True
        self._control_task = asyncio.create_task(self._control_loop(), name="engine-control")
        self._broadcast_task = asyncio.create_task(self._broadcast_loop(), name="engine-broadcast")
        self._contrib_task = asyncio.create_task(self._contrib_loop(), name="engine-contrib")

    async def stop(self) -> None:
        self._stop.set()
        self.experiments.cancel("shutdown")
        if self.experiments.task is not None and not self.experiments.task.done():
            # Let it record "cancelled" while storage is still open, but never hold up
            # the iDRAC-auto restore below for long.
            await asyncio.wait({self.experiments.task}, timeout=5)
        tasks = [t for t in (self._control_task, self._broadcast_task, self._contrib_task) if t]
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        for t in list(self._bg_tasks):
            t.cancel()
        await self._restore_auto_safe()
        await self.collector.stop()
        await self.storage.stop()

    async def _wait_for_first_reading(self) -> None:
        """Give the collector time to produce a CPU temperature before the first tick,
        so a normal startup does not log a spurious 'stale data' trip."""
        deadline = time.monotonic() + self.config.safety.stale_after_s
        while time.monotonic() < deadline:
            if SafetyMonitor.newest_temp_ts(self.collector.state.latest) is not None:
                return
            await asyncio.sleep(0.2)
        logger.warning("no CPU temperature after %.0fs; safety will hold iDRAC auto",
                       self.config.safety.stale_after_s)

    def _atexit_restore_auto(self) -> None:
        """Last-resort sync restore if the process exits without async shutdown."""
        if self._auto_restored or not self._started:
            return
        try:
            self.hw.restore_auto_sync()
        except Exception:
            logger.exception("atexit sync restore failed")

    async def _restore_auto_safe(self) -> None:
        if self._auto_restored:
            return
        self._auto_restored = True
        try:
            # Backend shutdown always re-sends auto (no idempotence skip).
            await self.hw.shutdown()
            await self.storage.insert_event("info", "engine", "Exit -> iDRAC auto restored")
        except Exception:
            logger.exception("async restore of iDRAC auto failed; trying sync path")
            self.hw.restore_auto_sync()

    # -------------------------------------------------------------- settings
    async def _load_runtime_settings(self) -> None:
        raw = await self.storage.get_all_settings()
        overrides = raw.get("overrides")
        if not overrides:
            return
        try:
            self._apply_config(RuntimeOverrides.model_validate(overrides).apply(self.base_config))
        except Exception as e:
            # Never refuse to start because of a stored setting: run on file config.
            logger.error("ignoring invalid stored overrides: %s", e)
            await self.storage.insert_event("error", "settings", f"Ignored invalid stored overrides: {e}")

    async def update_settings(self, overrides: dict[str, Any]) -> AppConfig:
        """Validate overrides against the file config, then persist and apply.
        Raises ValueError (pydantic ValidationError) without changing anything."""
        new_cfg = RuntimeOverrides.model_validate(overrides).apply(self.base_config)
        await self.storage.put_setting("overrides", overrides)
        self._apply_config(new_cfg)
        await self.storage.insert_event("info", "settings", "Settings updated", overrides)
        return new_cfg

    def _apply_config(self, cfg: AppConfig) -> None:
        self.config = cfg
        self.safety.update_config(cfg.safety)
        self.slew.update_config(cfg.safety)

    # ---------------------------------------------------------------- models
    async def _load_active_model(self) -> None:
        row = await self.storage.get_model()
        if row is not None:
            try:
                self.optimized.set_model(ThermalModel.from_dict(row["data"]), row["id"])
                logger.info("loaded thermal model #%s", row["id"])
            except Exception:
                logger.exception("stored model #%s is unreadable; ignored", row["id"])
        row = await self.storage.latest_model("contrib")
        if row is not None:
            try:
                self.optimized.set_contrib(ContribModel.from_dict(row["data"]), row["id"])
                logger.info("loaded contribution model #%s", row["id"])
            except Exception:
                logger.exception("stored contribution model #%s is unreadable; refit pending", row["id"])

    async def _contrib_loop(self) -> None:
        """Refit the fan contribution model from stored history, off the event loop."""
        await asyncio.sleep(CONTRIB_FIRST_FIT_S)
        while not self._stop.is_set():
            try:
                await self.refit_contrib()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("contribution model refit failed")
            await asyncio.sleep(CONTRIB_REFIT_S)

    async def refit_contrib(self) -> ContribModel | None:
        """Fit on all raw history (up to storage.raw_keep_days); store and use the result."""
        async with self._contrib_lock:
            fans, sockets = self.hw.fan_count, self.hw.socket_count
            rows = await self._contrib_history(contrib_keys(fans, sockets))
            model = await asyncio.to_thread(fit_contrib, rows, fans, sockets)
            if model is None:
                return None
            was_usable = self.optimized.contrib is not None and self.optimized.contrib.usable_reason() is None
            model_id = await self.storage.save_contrib_model(model.to_dict())
            self.optimized.set_contrib(model, model_id)
            if not was_usable and model.usable_reason() is None:
                msg = f"Fan contribution model #{model_id} is usable ({model.span_h:.1f} h of data)"
                await self.storage.insert_event("info", "model", msg, {"model_id": model_id})
                self._push_event("model", msg, {"model_id": model_id})
            return model

    async def _contrib_history(self, keys: list[str]) -> dict[str, Any]:
        """Aligned raw history for the fit, cached between refits: the first call reads
        everything (seconds, once), later calls only the samples since the last one."""
        import numpy as np

        now = time.time()
        oldest = now - self.config.storage.raw_keep_days * 86400
        cache = self._contrib_cache
        if cache is not None and (cache["keys"] != keys or now < cache["last_ts"] - 3600):
            cache = None  # fan/socket count changed, or the clock jumped back
        if cache is None:
            rows = await self.storage.aligned_rows(keys, oldest, now)
        else:
            new = await self.storage.aligned_rows(keys, cache["last_ts"] + 1e-3, now)
            rows = {k: np.concatenate([cache["rows"][k], new[k]]) for k in ["ts", *keys]}
        keep = rows["ts"] >= oldest
        rows = {k: v[keep] for k, v in rows.items()}
        last = float(rows["ts"][-1]) if len(rows["ts"]) else oldest
        self._contrib_cache = {"keys": list(keys), "last_ts": last, "rows": rows}
        return rows

    def contrib_payload(self) -> dict[str, Any]:
        """Contribution model for the dashboard, plus a noise/temperature trade-off:
        predicted steady CPU temperature (at today's load and inlet) and noise for
        every fan at the same duty, from min_pct to 100 %."""
        opt = self.optimized
        m = opt.contrib
        out: dict[str, Any] = {
            "model": None, "contrib_id": opt.contrib_id, "usable_reason": None,
            "plant": opt.last_info.get("plant"), "probe": opt.probe_payload(time.time()),
            "probe_enabled": self.config.optimizer.probe, "tradeoff": [],
        }
        if m is None:
            out["usable_reason"] = "no fit yet (needs about 25 minutes of history)"
            return out
        out["model"] = m.to_dict()
        out["usable_reason"] = m.usable_reason()
        out["shares"] = [[round(float(x), 3) for x in row] for row in m.shares()]
        out["ci_width"] = [round(float(x), 2) for x in m.ci_width()]
        temps = [s.temp_c for s in self.collector.state.latest.sockets[: m.sockets]]
        u_now = self.slew.current
        if u_now and len(u_now) == m.fans and all(t is not None for t in temps):
            import numpy as np

            T = np.array(temps, dtype=float)
            h_now = m.fan_term(np.array(u_now, dtype=float))
            for pct in list(range(self.config.safety.min_pct, 100, 5)) + [100]:
                u = np.full(m.fans, float(pct))
                pred = T + m.fan_term(u) - h_now
                noise = combined_noise_db([FanReading(rpm=int(m.rpm(i, pct))) for i in range(m.fans)])
                out["tradeoff"].append({"pct": pct, "temps": [round(float(x), 1) for x in pred],
                                        "noise_db": round(noise, 1)})
        return out

    async def activate_model(self, model_id: int) -> None:
        row = await self.storage.get_model(model_id)
        if row is None or row["kind"] != "thermal":
            raise ValueError("no such model")
        model = ThermalModel.from_dict(row["data"])
        if model.fans != self.hw.fan_count:
            raise ValueError("model fan count does not match hardware")
        await self.storage.activate_model(model_id)
        self.optimized.set_model(model, model_id)
        await self.storage.insert_event("info", "model", f"Model #{model_id} activated")

    async def _finish_learn(self) -> None:
        """Analyse the recording off the event loop, store the model, pick next mode."""
        learn = self.learn
        try:
            inlet = self.collector.state.latest.inlet_temp
            model = await asyncio.to_thread(learn.analyze, inlet)
            model_id = await self.storage.save_model("thermal", model.to_dict(), activate=True)
            self.optimized.set_model(model, model_id)
            warnings = model.quality.get("warnings") or []
            learn.state = "complete"
            learn.message = f"Model #{model_id} learned" + (f" with warnings: {'; '.join(warnings)}" if warnings else "")
            await self.storage.insert_event("info", "learn", learn.message, {"model_id": model_id})
            self._push_event("learn", learn.message, {"model_id": model_id})
            # A clean model goes straight to work; a doubtful one waits for the operator.
            if self._effective_mode == "learn":
                await self.set_mode("curve" if warnings else "optimized", source="learn")
        except Exception as e:
            logger.exception("learn analysis failed")
            learn.state = "failed"
            learn.message = f"Analysis failed: {e}"
            await self.storage.insert_event("error", "learn", learn.message)
            self._push_event("learn", learn.message)
            if self._effective_mode == "learn":
                await self.set_mode("curve", source="learn")

    @staticmethod
    def _learn_params(params: dict[str, Any]) -> LearnParams:
        p = LearnParams()
        base = int(params.get("base_pct", p.base_pct))
        step = int(params.get("step_pct", p.step_pct))
        if not 20 <= base <= 60 or not 10 <= step <= 50 or base + step > 100:
            raise ValueError("learn needs 20 <= base_pct <= 60, 10 <= step_pct <= 50, base+step <= 100")
        p.base_pct, p.step_pct = base, step
        if "min_settle_s" in params:
            p.min_settle_s = float(params["min_settle_s"])
        if "max_settle_s" in params:
            p.max_settle_s = float(params["max_settle_s"])
        if not 30 <= p.min_settle_s <= p.max_settle_s <= 1800:
            raise ValueError("learn needs 30 <= min_settle_s <= max_settle_s <= 1800")
        return p

    # ----------------------------------------------------------------- modes
    async def set_mode(self, mode: ModeName, params: dict[str, Any] | None = None,
                       source: str = "user") -> ModeName:
        """Switch the active mode. Learn/Optimized fall back to Curve when unavailable.

        `source` is "user" for operator requests; those cancel a running experiment.
        """
        params = params or {}
        if source == "user" and self.experiments.running:
            self.experiments.cancel(f"operator switched to {mode}")
        self._status_note = None
        if mode == "learn":
            self.learn.configure(self._learn_params(params))
        if mode in ("learn", "optimized"):
            m = self._modes[mode]
            reason = m.unavailable_reason(self.hw.fan_count) if mode == "optimized" else \
                m.unavailable_reason()  # type: ignore[attr-defined]
            if reason:
                self._status_note = f"{mode} unavailable ({reason}); using curve"
                mode = "curve"
        if self._effective_mode == "learn" and mode != "learn" and self._learn_forced_load:
            for s in range(self.hw.socket_count):
                self.hw.set_forced_load(s, None)  # type: ignore[attr-defined]
            self._learn_forced_load = False
        if mode == "learn" and self.hw.is_mock and self._effective_mode != "learn":
            # The simulator's synthetic workload swings constantly; learning needs it steady.
            for s in range(self.hw.socket_count):
                self.hw.set_forced_load(s, 50.0)  # type: ignore[attr-defined]
            self._learn_forced_load = True
        if mode == "manual":
            if "global_pct" in params:
                self.manual.set_global(int(params["global_pct"]))
            if "fans" in params:
                self.manual.set_fans([int(x) for x in params["fans"]])
            if self._effective_mode not in ("manual", "emergency"):
                self.manual.previous_mode = self._effective_mode
        if mode == "emergency" and self._effective_mode != "emergency":
            self._mode_before_emergency = self._effective_mode
        if self._effective_mode != mode:
            self._modes[self._effective_mode].on_exit()
            self._effective_mode = mode
            self._modes[mode].on_enter(self._build_context())
            await self.storage.insert_event("info", "mode", f"Mode -> {mode}", params or None)
            self._push_event("mode", f"Mode -> {mode}", params)
        self._requested_mode = mode
        return mode

    async def set_emergency(self, active: bool) -> None:
        if active:
            self.experiments.cancel("emergency")
            await self.set_mode("emergency", source="emergency")
            self._fire_alert("emergency", "Emergency cool activated", None)
        elif self._effective_mode == "emergency":
            back = self._mode_before_emergency if self._mode_before_emergency != "learn" else "curve"
            await self.set_mode(back, source="emergency")

    async def apply_manual(self, global_pct: int | None = None, fans: list[int] | None = None) -> None:
        if fans is not None:
            if len(fans) != self.hw.fan_count:
                raise ValueError(f"expected {self.hw.fan_count} fan values")
            self.manual.set_fans(fans)
        elif global_pct is not None:
            self.manual.set_global(global_pct)
        if self._effective_mode != "manual":
            await self.set_mode("manual")

    # ------------------------------------------------------------ main loops
    async def _control_loop(self) -> None:
        while not self._stop.is_set():
            t0 = time.perf_counter()
            try:
                await self._tick()
                self._tick_failures = 0
            except Exception:
                self._tick_failures += 1
                logger.exception("control tick failed (%d in a row)", self._tick_failures)
                if self._tick_failures >= MAX_TICK_FAILURES:
                    await self._fail_safe("Control loop failing; iDRAC auto")
            delay = max(0.0, self.config.intervals.control_s - (time.perf_counter() - t0))
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=delay)
            except TimeoutError:
                pass

    async def _fail_safe(self, reason: str) -> None:
        try:
            await self.hw.apply_command(FanCommand(kind="idrac_auto"))
            self.slew.note_applied(FanCommand(kind="idrac_auto"))
        except Exception:
            logger.exception("fail-safe iDRAC auto failed")
        if self._tick_failures == MAX_TICK_FAILURES:
            self._push_event("engine", reason)
            self._fire_alert("engine", reason, None)
            try:
                await self.storage.insert_event("error", "engine", reason)
            except Exception:
                logger.exception("could not record fail-safe event")

    async def _broadcast_loop(self) -> None:
        """Publish the latest state to WebSocket clients once per second."""
        while not self._stop.is_set():
            try:
                payload = self._build_tick_payload(self._build_context())
                self.broadcast.payload = payload
                self._publish({"type": "tick", **payload})
            except Exception:
                logger.exception("broadcast failed")
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=1.0)
            except TimeoutError:
                pass

    async def _tick(self) -> None:
        ctx = self._build_context()
        if self._effective_mode == "manual" and self.manual.timed_out(ctx):
            await self.storage.insert_event("info", "manual", "Manual timeout -> previous mode")
            await self.set_mode(self.manual.previous_mode)
            ctx = self._build_context()

        emergency_ui = self._effective_mode == "emergency"
        safety_dec = await self.safety.evaluate(
            ctx.snap,
            ipmi_failures=self.hw.consecutive_fan_cmd_failures,
            commanded_pcts=self.slew.current,
            emergency_ui_active=emergency_ui,
            now=ctx.now,
        )
        cmd = self._resolve_command(ctx, safety_dec)
        if self._effective_mode == "learn":
            await self._learn_housekeeping(safety_dec)
        try:
            await self.hw.apply_command(cmd)
            self.slew.note_applied(cmd)
        except Exception as e:
            logger.warning("fan command failed: %s", e)
            await self.storage.insert_event("error", "hardware", f"Fan command failed: {e}")
            # The failure counter moved; let safety decide again with the new count.
            retry = await self.safety.evaluate(
                ctx.snap,
                ipmi_failures=self.hw.consecutive_fan_cmd_failures,
                commanded_pcts=self.slew.current,
                emergency_ui_active=emergency_ui,
                now=ctx.now,
            )
            if retry.command is not None:
                self._notify_safety(retry)
                await self.hw.apply_command(retry.command)
                self.slew.note_applied(retry.command)

        await self._persist_samples(ctx)

    async def _learn_housekeeping(self, safety_dec: SafetyDecision) -> None:
        learn = self.learn
        if safety_dec.skip_mode and learn.state == "running":
            # 100 % or iDRAC-driven fans would corrupt the step responses.
            learn.abort(f"safety override: {safety_dec.event_message or 'safety'}")
        if learn.state == "aborted":
            await self.storage.insert_event("warning", "learn", learn.message)
            self._push_event("learn", learn.message)
            await self.set_mode("curve", source="learn")
        elif learn.state == "done":
            learn.state = "analyzing"
            task = asyncio.create_task(self._finish_learn(), name="learn-analysis")
            self._bg_tasks.add(task)
            task.add_done_callback(self._bg_tasks.discard)

    def _resolve_command(self, ctx: EngineContext, safety_dec: SafetyDecision) -> FanCommand:
        self._notify_safety(safety_dec)
        if safety_dec.skip_mode and safety_dec.command is not None:
            self._last_decision = None
            return safety_dec.command
        decision = self._modes[self._effective_mode].decide(ctx)
        self._last_decision = decision
        cmd = decision.command
        if cmd.kind in ("global_pct", "per_fan") and not decision.bypass_slew:
            cmd = self.slew.step(cmd)
        return cmd

    # ------------------------------------------------------- events & alerts
    def _publish(self, msg: dict[str, Any]) -> None:
        for q in list(self.broadcast.listeners):
            try:
                q.put_nowait(msg)
            except asyncio.QueueFull:
                # Slow client: drop the oldest message rather than block the engine.
                try:
                    q.get_nowait()
                    q.put_nowait(msg)
                except (asyncio.QueueEmpty, asyncio.QueueFull):
                    pass

    def subscribe_events(self) -> asyncio.Queue[dict[str, Any]]:
        q: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=100)
        self.broadcast.listeners.append(q)
        return q

    def unsubscribe_events(self, q: asyncio.Queue[dict[str, Any]]) -> None:
        if q in self.broadcast.listeners:
            self.broadcast.listeners.remove(q)

    def _push_event(self, source: str, message: str, data: dict[str, Any] | None = None) -> None:
        self._publish({"type": "event", "ts": time.time(), "source": source, "message": message, "data": data})

    def _notify_safety(self, dec: SafetyDecision) -> None:
        if dec.new_trip and dec.event_message:
            flags = [f.value for f in self.safety.state.flags if f != SafetyFlag.OK]
            self._push_event("safety", dec.event_message, {"flags": flags})
            self._fire_alert("safety", dec.event_message, {"flags": flags})
        if dec.cleared_trip is not None:
            self._push_event("safety", f"Cleared: {dec.cleared_trip.value}")
        fails = self.hw.consecutive_fan_cmd_failures
        if fails >= 3 > self._prev_ipmi_failures:
            self._fire_alert("ipmi", f"IPMI fan command failures reached {fails}", {"failures": fails})
        self._prev_ipmi_failures = fails

    def _fire_alert(self, kind: str, message: str, data: dict[str, Any] | None) -> None:
        """Fire-and-forget webhook; never blocks or breaks the control loop."""
        if not self.alerts.enabled:
            return

        async def _run() -> None:
            try:
                await asyncio.wait_for(self.alerts.send(kind, message, data), timeout=10.0)
            except Exception:
                logger.exception("alert dispatch failed")

        try:
            task = asyncio.get_running_loop().create_task(_run())
        except RuntimeError:
            return
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)

    # --------------------------------------------------------------- context
    def _build_context(self) -> EngineContext:
        """Copy the collector snapshot so modes see one consistent instant.
        Synchronous on purpose: collector updates are synchronous too, so no await
        can interleave a half-written snapshot."""
        latest = self.collector.state.latest
        snap = SensorSnapshot(
            ts=latest.ts,
            sockets=[s.copy() for s in latest.sockets],
            inlet_temp=latest.inlet_temp,
            exhaust_temp=latest.exhaust_temp,
            fans=[FanReading(rpm=f.rpm, cmd_pct=f.cmd_pct) for f in latest.fans],
            power_w=latest.power_w,
            fans_ts=latest.fans_ts,
            inlet_ts=latest.inlet_ts,
            exhaust_ts=latest.exhaust_ts,
            power_ts=latest.power_ts,
        )
        while len(snap.fans) < self.hw.fan_count:
            snap.fans.append(FanReading())
        return EngineContext(
            snap=snap,
            safety=self.safety.state,
            config=self.config,
            active_mode_name=self._effective_mode,
            fan_count=self.hw.fan_count,
            now=time.time(),
            commanded_pcts=list(self.slew.current) if self.slew.current else None,
        )

    # ----------------------------------------------------------- persistence
    async def _persist_samples(self, ctx: EngineContext) -> None:
        # History is logged every storage.persist_s, not every control tick, to keep
        # disk load low. Safety events are stored separately as they happen.
        last = self._last_persist
        if last is not None and 0 <= ctx.now - last < self.config.storage.persist_s:
            return  # (a backwards clock jump makes the difference negative: log, re-anchor)
        self._last_persist = ctx.now
        # One timestamp per sample set for every key, so scatter queries can join on ts.
        ts = round(ctx.now, 3)
        rows: list[tuple[float, str, float]] = []
        for s in ctx.snap.sockets:
            if s.temp_c is not None:
                rows.append((ts, f"cpu{s.socket}_temp", s.temp_c))
            if s.core_max_c is not None:
                rows.append((ts, f"cpu{s.socket}_core_max", s.core_max_c))
            rows.append((ts, f"cpu{s.socket}_load", s.load_pct))
        for key, val in (("inlet_temp", ctx.snap.inlet_temp), ("exhaust_temp", ctx.snap.exhaust_temp),
                         ("power_w", ctx.snap.power_w)):
            if val is not None:
                rows.append((ts, key, float(val)))
        if ctx.snap.fans_ts is not None:
            for i, f in enumerate(ctx.snap.fans):
                rows.append((ts, f"fan{i}_rpm", float(f.rpm)))
            rows.append((ts, "noise_db", combined_noise_db(ctx.snap.fans)))
        if self.slew.current:
            for i, p in enumerate(self.slew.current):
                rows.append((ts, f"fan{i}_cmd_pct", float(p)))
        rows.append((ts, "mode", float(MODE_CODES.get(self._effective_mode, -1))))
        rows.append((ts, "safety_code", float(safety_code_from_flags(self.safety.state.flags))))
        await self.storage.enqueue_samples(rows)

    # --------------------------------------------------------------- payload
    def _stale_fields(self, snap: SensorSnapshot, now: float) -> list[str]:
        cfg = self.config.safety
        out: list[str] = []
        for s in snap.sockets:
            if s.temp_ts is None or now - s.temp_ts >= cfg.stale_after_s:
                out.append(f"cpu{s.socket}_temp")
        if snap.fans_ts is None or now - snap.fans_ts >= cfg.fan_stale_after_s:
            out.append("fans")
        for name, ts in (("inlet", snap.inlet_ts), ("exhaust", snap.exhaust_ts), ("power", snap.power_ts)):
            if ts is None or now - ts >= cfg.fan_stale_after_s:
                out.append(name)
        return out

    def _build_tick_payload(self, ctx: EngineContext) -> dict[str, Any]:
        dec = self._last_decision
        cpu = []
        for i, s in enumerate(ctx.snap.sockets):
            cpu.append({
                "temp": s.temp_c,
                "core_max": s.core_max_c,
                "load": s.load_pct,
                "target": dec.targets[i] if dec and dec.targets and i < len(dec.targets) else None,
                "pred": dec.preds[i] if dec and dec.preds and i < len(dec.preds) else None,
            })
        cmd = ctx.commanded_pcts
        fans = [
            {"rpm": f.rpm, "cmd_pct": cmd[i] if cmd and i < len(cmd) else None}
            for i, f in enumerate(ctx.snap.fans)
        ]
        payload: dict[str, Any] = {
            "ts": ctx.now,
            "mode": self._effective_mode,
            "safety": [f.value for f in self.safety.state.flags if f != SafetyFlag.OK] or ["ok"],
            "cpu": cpu,
            "inlet": ctx.snap.inlet_temp,
            "exhaust": ctx.snap.exhaust_temp,
            "power_w": ctx.snap.power_w,
            "fans": fans,
            "noise_db": combined_noise_db(ctx.snap.fans) if ctx.snap.fans_ts else None,
            "stale": self._stale_fields(ctx.snap, ctx.now),
            "note": self._status_note or (dec.note if dec else None),
        }
        if self._effective_mode == "manual":
            payload["manual_remaining_s"] = self.manual.remaining_s(ctx)
        for name in ("learn", "optimized"):
            extra = getattr(self._modes[name], "status_payload", None)
            if callable(extra) and self._effective_mode == name:
                payload[name] = extra()
        exp = self.experiments.status_payload()
        if exp is not None:
            payload["experiment"] = exp
        return payload

    def status_dict(self) -> dict[str, Any]:
        return {
            "mode": self._effective_mode,
            "requested_mode": self._requested_mode,
            "manual_previous": self.manual.previous_mode,
            "note": self._status_note,
            "safety": [f.value for f in self.safety.state.flags if f != SafetyFlag.OK] or ["ok"],
            "last_trip": self.safety.state.last_trip_message,
            "mode_codes": MODE_CODES,
            "safety_codes": SAFETY_CODES,
            "fan_control_supported": self.hw.fan_control_supported,
            "is_mock": self.hw.is_mock,
            "fan_count": self.hw.fan_count,
            "socket_count": self.hw.socket_count,
            "readings": self._build_tick_payload(self._build_context()),
        }
