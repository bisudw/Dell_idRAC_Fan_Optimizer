"""Learn mode: system identification by step tests.

Sequence:
  baseline     all fans at base_pct until CPU temps are steady
  step i       fan i at base+step, others at base, until steady
  recover i    all fans at base until steady (also the baseline for step i+1)
  sweep        global 20..100 %, short holds, to fit PWM->RPM per fan
Then `analyze()` turns the recording into a ThermalModel.

G[s][i] uses the average of the steady temperature before *and* after step i as
reference, which cancels slow drift (inlet temperature, background load).
Safety rules stay active; any safety override aborts the run (the engine calls
`abort()`), because 100 % or iDRAC-driven fans would corrupt the measurement.
"""

from __future__ import annotations

import logging
import math
import statistics
from dataclasses import dataclass, field
from typing import Any

import numpy as np

from fancontrol.hardware.base import FanCommand
from fancontrol.model.thermal import ThermalModel, fit_rpm_curve, fit_step, fit_tau_pooled
from fancontrol.modes.base import EngineContext, ModeDecision, ModeName

logger = logging.getLogger(__name__)

# Inlet readings older than this are not used (IPMI slow loop runs every few seconds).
INLET_MAX_AGE_S = 30.0
# Inlet low-pass time constant, near the CPU package thermal time constant.
INLET_FILTER_TAU_S = 60.0
# Transients smaller than this (1 degC sensors) carry no usable shape for the tau fit.
POOL_MIN_DELTA_C = 0.6
DEFAULT_TAU_S = 60.0
TAU_MIN_S, TAU_MAX_S = 10.0, 300.0

# Model quality gate. Any failed check becomes a warning, and a model with warnings
# is never activated for Optimized automatically. Thresholds are in degC because the
# limit is the sensor: coretemp reports whole degrees.
QG_MIN_DOMINANT_C = 1.5   # strongest fan must move each CPU at least this much
QG_MAX_HEATING_C = 0.5    # a fan "heating" a CPU by more than this = noise > signal
QG_MAX_REF_DRIFT_C = 1.0  # reference before vs after one step must agree this well
QG_MIN_STEP_PCT = 20      # smaller steps give sub-degree changes
QG_MIN_LOAD_PCT = 25.0    # near idle, fan effects are too small to measure


@dataclass
class LearnParams:
    base_pct: int = 30
    step_pct: int = 30
    # A first-order response is only ~98 % complete after 4 tau; R720 package
    # temperatures have tau ~ 30-70 s, so anything shorter biases every gain low
    # (the steadiness test alone cannot tell a slow tail from sensor noise).
    min_settle_s: float = 240.0
    max_settle_s: float = 600.0
    window_s: float = 60.0
    # Max temperature drift over the window (coretemp resolution is 1 C).
    drift_band_c: float = 0.8
    # Descending, so Learn ends at low duty: the next mode then starts quiet instead of
    # at 100 % (with a poor model, Optimized took minutes to come down from there).
    sweep_levels: list[int] = field(default_factory=lambda: [100, 90, 80, 70, 60, 50, 40, 30, 20])
    sweep_hold_s: float = 20.0

    def estimate_s(self, fans: int) -> float:
        """Rough duration for the progress bar."""
        settle = (self.min_settle_s + self.max_settle_s) / 2
        return settle * (1 + 2 * fans) + self.sweep_hold_s * len(self.sweep_levels)


@dataclass
class Phase:
    kind: str  # baseline | step | recover | sweep
    fan: int | None = None
    level: int | None = None
    started: float = 0.0
    ended: float = 0.0
    timed_out: bool = False
    samples: list[tuple[float, list[float], list[int], list[float]]] = field(default_factory=list)
    # (t, socket temps, fan rpms, socket loads)


class LearnMode:
    name: ModeName = "learn"

    def __init__(self) -> None:
        self.params = LearnParams()
        self.state = "idle"  # idle | running | done | aborted | analyzing | failed
        self.message = ""
        self.phases: list[Phase] = []
        self._plan: list[Phase] = []
        self._fan_count = 0
        self._socket_count = 0
        self._start_ts = 0.0
        self._now = 0.0
        self._use_inlet = False
        self._inlet_f: float | None = None  # low-passed inlet temperature
        self._inlet_f_ts = 0.0
        self.result: ThermalModel | None = None

    # ------------------------------------------------------------ lifecycle
    def unavailable_reason(self) -> str | None:
        return None

    def configure(self, params: LearnParams) -> None:
        self.params = params

    def on_enter(self, ctx: EngineContext) -> None:
        self._fan_count = ctx.fan_count
        self._socket_count = len(ctx.snap.sockets) or 2
        p = self.params
        self._plan = [Phase("baseline")]
        for i in range(self._fan_count):
            self._plan += [Phase("step", fan=i), Phase("recover", fan=i)]
        self._plan += [Phase("sweep", level=lv) for lv in p.sweep_levels]
        self.phases = []
        self.result = None
        # Record CPU temperature as rise above inlet when an inlet sensor exists.
        # CPU temp follows inlet ~1:1, so room/AC swings would otherwise show up as
        # fake fan effects (a 1-2 C swing is the same size as one fan's effect).
        self._use_inlet = ctx.snap.inlet_temp is not None
        self._inlet_f = None
        self._inlet_f_ts = ctx.now
        self.state = "running"
        self.message = "Baseline: waiting for steady temperatures"
        self._start_ts = ctx.now
        self._now = ctx.now
        self._begin_next(ctx.now)

    def on_exit(self) -> None:
        if self.state == "running":
            self.abort("mode changed")

    def abort(self, reason: str) -> None:
        if self.state == "running":
            self.state = "aborted"
            self.message = f"Aborted: {reason}"
            logger.warning("learn aborted: %s", reason)

    # --------------------------------------------------------------- decide
    def decide(self, ctx: EngineContext) -> ModeDecision:
        self._now = ctx.now
        if self.state != "running" or not self.phases:
            return ModeDecision(command=FanCommand(kind="global_pct", global_pct=self.params.base_pct),
                                note=self.message, bypass_slew=True)
        ph = self.phases[-1]
        temps = [s.temp_c for s in ctx.snap.sockets]
        inlet = ctx.snap.inlet_temp
        inlet_ok = inlet is not None and (ctx.snap.inlet_ts is None or ctx.now - ctx.snap.inlet_ts < INLET_MAX_AGE_S)
        # With inlet compensation every sample must have it: mixing absolute and
        # relative temperatures in one run would corrupt the gains, so skip the tick.
        if inlet_ok and self._use_inlet:
            # Low-pass the inlet: the CPU follows room temperature with thermal lag, and
            # the R720 sensor's 1 C quantisation steps must not appear as CPU steps.
            if self._inlet_f is None:
                self._inlet_f = float(inlet)  # type: ignore[arg-type]
            else:
                dt = max(0.0, ctx.now - self._inlet_f_ts)
                self._inlet_f += (1 - math.exp(-dt / INLET_FILTER_TAU_S)) * (float(inlet) - self._inlet_f)  # type: ignore[arg-type]
            self._inlet_f_ts = ctx.now
        if all(t is not None for t in temps) and ctx.snap.fans_ts is not None and (inlet_ok or not self._use_inlet):
            ref = self._inlet_f if self._use_inlet and self._inlet_f is not None else 0.0
            ph.samples.append((ctx.now, [float(t) - ref for t in temps],  # type: ignore[operator]
                               [f.rpm for f in ctx.snap.fans], [s.load_pct for s in ctx.snap.sockets]))
        if self._phase_complete(ph, ctx.now):
            ph.ended = ctx.now
            if not self._begin_next(ctx.now):
                self.state = "done"
                self.message = "Measurements complete; analysing"
        return ModeDecision(command=self._command(self.phases[-1]), note=self.message, bypass_slew=True)

    def _command(self, ph: Phase) -> FanCommand:
        p = self.params
        if ph.kind == "sweep":
            return FanCommand(kind="global_pct", global_pct=int(ph.level or p.base_pct))
        pcts = [p.base_pct] * self._fan_count
        if ph.kind == "step" and ph.fan is not None:
            pcts[ph.fan] = min(100, p.base_pct + p.step_pct)
        return FanCommand(kind="per_fan", fan_pcts=pcts)

    def _begin_next(self, now: float) -> bool:
        if not self._plan:
            return False
        ph = self._plan.pop(0)
        ph.started = now
        self.phases.append(ph)
        if ph.kind == "step":
            self.message = f"Step test: fan {ph.fan + 1} raised"  # type: ignore[operator]
        elif ph.kind == "recover":
            self.message = f"Recovering after fan {ph.fan + 1}"  # type: ignore[operator]
        elif ph.kind == "sweep":
            self.message = f"RPM sweep at {ph.level}%"
        return True

    def _phase_complete(self, ph: Phase, now: float) -> bool:
        p = self.params
        elapsed = now - ph.started
        if ph.kind == "sweep":
            return elapsed >= p.sweep_hold_s
        if elapsed >= p.max_settle_s:
            ph.timed_out = True
            return True
        return elapsed >= p.min_settle_s and self._steady(ph, now)

    def _steady(self, ph: Phase, now: float) -> bool:
        """Steady when the fitted drift over the last window is below the band."""
        win = [s for s in ph.samples if s[0] >= now - self.params.window_s]
        if len(win) < 5 or win[-1][0] - win[0][0] < self.params.window_s * 0.8:
            return False
        t = np.array([s[0] for s in win])
        for sock in range(len(win[0][1])):
            y = np.array([s[1][sock] for s in win])
            slope = np.polyfit(t - t[0], y, 1)[0]
            if abs(slope) * self.params.window_s > self.params.drift_band_c:
                return False
        return True

    # ------------------------------------------------------------- progress
    def status_payload(self) -> dict[str, Any]:
        total = 1 + 2 * self._fan_count + len(self.params.sweep_levels)
        done = max(0, len(self.phases) - 1) if self.state == "running" else len(self.phases)
        cur = self.phases[-1] if self.phases else None
        return {
            "state": self.state,
            "message": self.message,
            "phase": cur.kind if cur else None,
            "fan": cur.fan if cur else None,
            "progress": min(1.0, done / total) if total else 0.0,
            "elapsed_s": self._now - self._start_ts if self.phases else 0.0,
            "estimate_s": self.params.estimate_s(self._fan_count),
            "partial_G": self.partial_gains(),
        }

    def partial_gains(self) -> list[list[float | None]]:
        """G from completed step/recover pairs so far, for the live heatmap."""
        out: list[list[float | None]] = [[None] * self._fan_count for _ in range(self._socket_count)]
        for i in range(self._fan_count):
            g = self._gain_for_fan(i)
            if g is not None:
                for s in range(self._socket_count):
                    out[s][i] = g[s]
        return out

    # ------------------------------------------------------------- analysis
    def _tail_mean(self, ph: Phase, idx: int, which: int = 1) -> float | None:
        """Mean of the last `window_s` of a phase for socket temps (which=1) or rpms (which=2)."""
        if not ph.samples:
            return None
        end = ph.samples[-1][0]
        vals = [s[which][idx] for s in ph.samples if s[0] >= end - self.params.window_s]
        return float(statistics.fmean(vals)) if vals else None

    def _pair(self, fan: int) -> tuple[Phase, Phase, Phase] | None:
        """(pre, step, post) phases for fan `fan`, if all three finished."""
        for k, ph in enumerate(self.phases):
            if ph.kind == "step" and ph.fan == fan and k + 1 < len(self.phases) and k >= 1:
                post = self.phases[k + 1]
                if post.kind == "recover" and post.ended:
                    return self.phases[k - 1], ph, post
        return None

    def _gain_for_fan(self, fan: int) -> list[float] | None:
        trio = self._pair(fan)
        if trio is None:
            return None
        pre, step, post = trio
        out = []
        for s in range(self._socket_count):
            a, b, c = self._tail_mean(pre, s), self._tail_mean(step, s), self._tail_mean(post, s)
            if a is None or b is None or c is None:
                return None
            out.append((b - (a + c) / 2) / self.params.step_pct)
        return out

    def _quality_warnings(self, steps: list[list[dict[str, Any]]], loads: list[float]) -> list[str]:
        """Checks that the measured fan effects are larger than the measurement noise.

        On a real R720 at ~10 % load, a 10 % step moved the CPUs by ~0.3 degC while the
        reference drifted ~3 degC: the model was noise, yet it had no warning and
        Optimized ran the fans at ~70 % with the CPUs 5-10 degC below target.
        """
        p, n_s, n_f = self.params, self._socket_count, self._fan_count
        out: list[str] = []
        mean_load = statistics.fmean(loads) if loads else 0.0
        if mean_load < QG_MIN_LOAD_PCT:
            out.append(f"CPU load was only {mean_load:.0f}% during Learn; at idle the fans change CPU "
                       f"temperature too little to measure. Run Learn under a steady load "
                       f"(e.g. stress-ng at 50-70%)")
        if p.step_pct < QG_MIN_STEP_PCT:
            out.append(f"Step size {p.step_pct}% is too small for 1 degC sensors; use at least {QG_MIN_STEP_PCT}%")
        for s in range(n_s):
            deltas = [steps[i][s]["delta_c"] for i in range(n_f)]
            strongest = min(deltas)
            if strongest > -QG_MIN_DOMINANT_C:
                out.append(f"CPU{s + 1}: strongest fan changed it by only {abs(strongest):.1f} degC "
                           f"(need >= {QG_MIN_DOMINANT_C} degC); the fan effects are below sensor noise")
            heating = [(i, d) for i, d in enumerate(deltas) if d > QG_MAX_HEATING_C]
            if heating:
                fans = ", ".join(f"fan {i + 1} (+{d:.1f})" for i, d in heating)
                out.append(f"CPU{s + 1}: {fans} appeared to heat it, which is impossible: "
                           f"noise is larger than the fan effect")
        for i in range(n_f):
            trio = self._pair(i)
            if trio is None:
                continue
            pre, _, post = trio
            for s in range(n_s):
                a, c = self._tail_mean(pre, s), self._tail_mean(post, s)
                if a is not None and c is not None and abs(a - c) > QG_MAX_REF_DRIFT_C:
                    out.append(f"CPU{s + 1}: temperature drifted {abs(a - c):.1f} degC around the fan {i + 1} "
                               f"test (load or room changed); that fan's result is unreliable")
        return out

    def analyze(self, inlet_c: float | None = None) -> ThermalModel:
        """Build the model. CPU-heavy (curve fits): call from a worker thread."""
        p = self.params
        n_s, n_f = self._socket_count, self._fan_count
        G = [[0.0] * n_f for _ in range(n_s)]
        steps: list[list[dict[str, Any]]] = []
        fan_map: list[int] = []
        taus: list[list[float]] = [[] for _ in range(n_s)]
        pooled: list[list[tuple[np.ndarray, np.ndarray]]] = [[] for _ in range(n_s)]
        for i in range(n_f):
            trio = self._pair(i)
            if trio is None:
                raise ValueError(f"missing step data for fan {i + 1}")
            pre, step, post = trio
            fits = []
            for s in range(n_s):
                a, b, c = self._tail_mean(pre, s), self._tail_mean(step, s), self._tail_mean(post, s)
                ref = (a + c) / 2  # type: ignore[operator]
                t = np.array([x[0] for x in step.samples])
                y = np.array([x[1][s] for x in step.samples])
                fit = fit_step(t, y, p.step_pct, ref, b)  # type: ignore[arg-type]
                G[s][i] = min(0.0, fit.gain)  # a fan can't heat a CPU; positive = noise
                if fit.tau_s and fit.r2 and fit.r2 > 0.6 and fit.gain < -0.01:
                    taus[s].append(fit.tau_s)
                # Normalised step-up and recovery transients for the pooled tau fit.
                for ph, start, end in ((step, a, b), (post, b, c)):
                    if abs(end - start) >= POOL_MIN_DELTA_C and len(ph.samples) >= 8:  # type: ignore[operator]
                        tt = np.array([x[0] for x in ph.samples])
                        yy = np.array([x[1][s] for x in ph.samples])
                        pooled[s].append((tt - tt[0], (yy - start) / (end - start)))  # type: ignore[operator]
                fits.append({**fit.__dict__, "timed_out": step.timed_out})
            steps.append(fits)
            # The RPM sensor that rose most during this step belongs to IPMI fan i.
            rise = [(self._tail_mean(step, f, 2) or 0) - (self._tail_mean(pre, f, 2) or 0) for f in range(n_f)]
            fan_map.append(int(np.argmax(rise)))

        sweep_pcts: list[float] = []
        sweep_rpm: list[list[float]] = [[] for _ in range(n_f)]
        for ph in self.phases:
            if ph.kind == "sweep" and ph.samples:
                half = ph.samples[len(ph.samples) // 2:]
                sweep_pcts.append(float(ph.level or 0))
                for f in range(n_f):
                    sweep_rpm[f].append(float(statistics.fmean(s[2][fan_map[f]] for s in half)))
        rpm_fit = [fit_rpm_curve(sweep_pcts, sweep_rpm[f]) for f in range(n_f)]

        loads = [sum(s[3]) / len(s[3]) for ph in self.phases if ph.kind != "sweep" for s in ph.samples]
        load_std = statistics.pstdev(loads) if len(loads) > 1 else 0.0
        warnings = []
        if load_std > 10:
            warnings.append(f"CPU load varied a lot during learning (std {load_std:.0f}%); results may be noisy")
        if any(ph.timed_out for ph in self.phases):
            warnings.append("Some phases hit the settle timeout before temperatures were steady")
        if len(set(fan_map)) != n_f:
            warnings.append("Fan index to RPM sensor mapping is ambiguous")
        warnings += self._quality_warnings(steps, loads)
        tau_s = []
        for s in range(n_s):
            pf = fit_tau_pooled(pooled[s])
            tau = pf[0] if pf else (float(np.median(taus[s])) if taus[s] else DEFAULT_TAU_S)
            # The optimizer's observer divides by tau: keep it in a physical range.
            tau_s.append(min(TAU_MAX_S, max(TAU_MIN_S, tau)))
        return ThermalModel(
            sockets=n_s,
            fans=n_f,
            G=G,
            tau_s=tau_s,
            base_pct=p.base_pct,
            rpm_fit=rpm_fit,
            fan_map=fan_map,
            inlet_c=inlet_c,
            quality={"load_std": load_std, "mean_load": statistics.fmean(loads) if loads else None,
                     "warnings": warnings, "duration_s": self._now - self._start_ts,
                     "inlet_compensated": self._use_inlet},
            steps=steps,
        )
