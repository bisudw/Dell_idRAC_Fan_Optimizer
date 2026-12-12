"""A/B experiments: run modes back to back and compare their statistics.

Each arm runs one mode for N minutes. The first `settle_frac` of every arm is
discarded (the previous mode's thermal state is still decaying), the rest is
summarised from the stored samples. Arms can repeat (ABAB...) so slow drift in
room temperature or workload does not favour whichever mode ran last.

Any manual mode change or emergency cancels the experiment: an operator taking
control always wins over a measurement.
"""

from __future__ import annotations

import asyncio
import logging
import statistics
import time
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, Field, field_validator

if TYPE_CHECKING:
    from fancontrol.engine import Engine

logger = logging.getLogger(__name__)

ARM_MODES = ("idrac_auto", "curve", "optimized")


class ArmSpec(BaseModel):
    mode: str
    minutes: float = Field(20, ge=1, le=240)

    @field_validator("mode")
    @classmethod
    def _mode(cls, v: str) -> str:
        if v not in ARM_MODES:
            raise ValueError(f"mode must be one of {ARM_MODES}")
        return v


class ExperimentSpec(BaseModel):
    name: str = Field("Comparison", max_length=80)
    arms: list[ArmSpec] = Field(default_factory=lambda: [ArmSpec(mode="curve"), ArmSpec(mode="optimized")],
                                min_length=2, max_length=6)
    repeats: int = Field(1, ge=1, le=5)
    settle_frac: float = Field(0.3, ge=0, le=0.8)
    # Simulator only: hold CPU load fixed so arms see the same workload.
    sim_load_pct: float | None = Field(None, ge=0, le=100)

    def total_minutes(self) -> float:
        return sum(a.minutes for a in self.arms) * self.repeats


def _p95(vals: list[float]) -> float | None:
    if not vals:
        return None
    s = sorted(vals)
    return s[min(len(s) - 1, int(0.95 * (len(s) - 1)))]


def _mean(vals: list[float]) -> float | None:
    return statistics.fmean(vals) if vals else None


class ExperimentRunner:
    def __init__(self, engine: Engine) -> None:
        self.engine = engine
        self.exp_id: int | None = None
        self.spec: ExperimentSpec | None = None
        self.task: asyncio.Task[None] | None = None
        self.results: dict[str, Any] = {}
        self.current: dict[str, Any] | None = None
        self._cancel_reason: str | None = None
        self._restore_on_cancel = False

    @property
    def running(self) -> bool:
        return self.task is not None and not self.task.done()

    async def start(self, spec: ExperimentSpec) -> int:
        if self.running:
            raise ValueError("an experiment is already running")
        if spec.total_minutes() > 24 * 60:
            raise ValueError("experiment longer than 24 h")
        if any(a.mode == "optimized" for a in spec.arms):
            # Without a usable model Optimized only follows the curve: nothing to compare.
            reason = self.engine.optimized.plant_reason(self.engine.hw.fan_count, self.engine.hw.socket_count)
            if reason:
                raise ValueError(f"optimized unavailable: {reason}")
        self.spec = spec
        self._cancel_reason = None
        self.results = {"status": "running", "arms": [], "target_c": self.engine.config.optimizer.targets()[1]}
        self.exp_id = await self.engine.storage.create_experiment(spec.name, spec.model_dump())
        self.task = asyncio.create_task(self._run(), name="experiment")
        return self.exp_id

    def cancel(self, reason: str, restore: bool = False) -> None:
        """Stop the run. `restore` returns to the pre-experiment mode; leave it False
        when the caller is about to set a mode itself (operator, emergency, shutdown)."""
        if self.running and self.task is not None:
            self._cancel_reason = reason
            self._restore_on_cancel = restore
            self.task.cancel()

    def status_payload(self) -> dict[str, Any] | None:
        if not self.running:
            return None
        return {"id": self.exp_id, "name": self.spec.name if self.spec else None, **(self.current or {})}

    async def _run(self) -> None:
        eng, spec = self.engine, self.spec
        assert spec is not None and self.exp_id is not None
        prev_mode = eng.effective_mode if eng.effective_mode not in ("learn", "emergency") else "curve"
        hw = eng.hw
        if spec.sim_load_pct is not None and hw.is_mock:
            for s in range(hw.socket_count):
                hw.set_forced_load(s, spec.sim_load_pct)  # type: ignore[attr-defined]
        total = len(spec.arms) * spec.repeats
        k = 0
        try:
            for rep in range(spec.repeats):
                for arm in spec.arms:
                    k += 1
                    await eng.set_mode(arm.mode, source="experiment")  # type: ignore[arg-type]
                    t0 = time.time()
                    t1 = t0 + arm.minutes * 60
                    while time.time() < t1:
                        self.current = {"arm": arm.mode, "repeat": rep + 1, "index": k, "total": total,
                                        "arm_remaining_s": t1 - time.time(), "progress": (k - 1 + (time.time() - t0) / (t1 - t0)) / total}
                        await asyncio.sleep(1.0)
                    stats = await self._arm_stats(arm.mode, t0 + (t1 - t0) * spec.settle_frac, t1)
                    stats.update({"repeat": rep + 1, "started_ts": t0, "ended_ts": t1})
                    self.results["arms"].append(stats)
                    await eng.storage.update_experiment(self.exp_id, self.results, ended=False)
            self.results["status"] = "done"
            self.results["summary"] = self._summary()
        except asyncio.CancelledError:
            self.results["status"] = "cancelled"
            self.results["reason"] = self._cancel_reason or "cancelled"
            self.results["summary"] = self._summary()
        except Exception as e:
            logger.exception("experiment failed")
            self.results["status"] = "failed"
            self.results["reason"] = str(e)
        finally:
            self.current = None
            if spec.sim_load_pct is not None and hw.is_mock:
                for s in range(hw.socket_count):
                    hw.set_forced_load(s, None)  # type: ignore[attr-defined]
            # Return to the operator's mode unless they already took over. First, so a
            # storage error below can't leave the fans in the last arm's mode.
            if self._cancel_reason is None or self._restore_on_cancel:
                await eng.set_mode(prev_mode, source="experiment")  # type: ignore[arg-type]
            try:
                await eng.storage.update_experiment(self.exp_id, self.results, ended=True)
                await eng.storage.insert_event("info", "experiment",
                                               f"Experiment {self.exp_id} {self.results['status']}")
            except Exception:
                logger.exception("could not store experiment results")

    async def _arm_stats(self, mode: str, from_ts: float, to_ts: float) -> dict[str, Any]:
        eng = self.engine
        n_s, n_f = eng.hw.socket_count, eng.hw.fan_count
        keys = ([f"cpu{s}_temp" for s in range(n_s)] + [f"fan{i}_rpm" for i in range(n_f)]
                + ["noise_db", "power_w", "safety_code", "inlet_temp"])
        v = await eng.storage.window_values(keys, from_ts, to_ts)
        target = eng.config.optimizer.target_load
        cpu = []
        for s in range(n_s):
            t = v[f"cpu{s}_temp"]
            cpu.append({"avg": _mean(t), "p95": _p95(t), "max": max(t) if t else None,
                        "above_target_frac": (sum(1 for x in t if x > target) / len(t)) if t else None})
        return {
            "mode": mode,
            "samples": len(v["noise_db"]),
            "cpu": cpu,
            "fan_rpm_avg": [_mean(v[f"fan{i}_rpm"]) for i in range(n_f)],
            "noise_db_avg": _mean(v["noise_db"]),
            "power_w_avg": _mean(v["power_w"]),
            "inlet_avg": _mean(v["inlet_temp"]),
            "safety_frac": (sum(1 for x in v["safety_code"] if x > 0) / len(v["safety_code"]))
            if v["safety_code"] else None,
        }

    def _summary(self) -> dict[str, Any]:
        """Average arms of the same mode across repeats."""
        by_mode: dict[str, list[dict[str, Any]]] = {}
        for a in self.results.get("arms", []):
            by_mode.setdefault(a["mode"], []).append(a)
        out: dict[str, Any] = {}
        for mode, arms in by_mode.items():
            def avg(f):
                vals = [f(a) for a in arms]
                vals = [x for x in vals if x is not None]
                return _mean(vals)
            out[mode] = {
                "cpu_avg": avg(lambda a: max((c["avg"] for c in a["cpu"] if c["avg"] is not None), default=None)),
                "cpu_max": avg(lambda a: max((c["max"] for c in a["cpu"] if c["max"] is not None), default=None)),
                "noise_db": avg(lambda a: a["noise_db_avg"]),
                "power_w": avg(lambda a: a["power_w_avg"]),
                "rpm_avg": avg(lambda a: _mean([x for x in a["fan_rpm_avg"] if x is not None])),
                "safety_frac": avg(lambda a: a["safety_frac"]),
            }
        return out
