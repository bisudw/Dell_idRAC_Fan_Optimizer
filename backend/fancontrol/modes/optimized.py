"""Optimized mode: quietest fan mix that keeps every socket at or below its target.

Plant (what the fans do to each CPU), steady state per socket s:
    T_s = c_s + h_s(u)
u is fan duty, c_s an unknown, slowly varying offset (CPU load, inlet temperature,
model bias) and h the fan effect from one of two models:
  * ContribModel (preferred): fitted continuously from normal operating data,
    h_s(u) = sum_i g_si * 1000/rpm_i(u_i). Fans with small g_si for a socket hardly
    cool it, and the 1/rpm shape gives diminishing returns, so the cheapest way to
    hold a target is the fans that matter, at moderate speed, and the rest at minimum.
  * ThermalModel (Learn step test): linear, h_s(u) = G[s] . u.
Dynamics are first order, tau * dT/dt = c + h(u) - T. A disturbance observer runs
this forward with the duties actually applied and corrects its temperature state
and c from the measurement error, so c + h(u) is the steady-state temperature
for any candidate duty, with no lag mismatch between measurement and command.

Each tick:
  1. Observer update -> c_s.
  2. Target per socket rises with load: idle target -> load target (from the
     priority preset: quiet / balanced / performance, or custom values).
  3. Solve   min  sum_i (rpm_i(u_i) / 1000)^5          (acoustic power ~ rpm^5)
             s.t. c + h(u) <= target,  min_pct <= u_i <= 100        (SLSQP)
  4. Guard rails, with the Curve mode's duty as reference:
       socket well above target      -> not quieter than curve
       predictions proven unreliable -> exactly the curve
       hot exhaust air               -> not quieter than curve (cools DIMMs, RAID, NICs)
       every socket below target-2C  -> not louder than curve (until one reaches target)
     So a wrong model can cost cooling headroom or quietness only within the curve's
     envelope, and the safety layer still overrides everything.
  5. Probing: with thermal headroom, one fan at a time runs +probe_amp_pct for
     probe_s, then all rest for probe_rest_s. Fans that always move together cannot
     be told apart by statistics; this supplies the contrast. The least-resolved
     fan (widest confidence interval) goes first; probing stops once all are resolved.
Without a usable model the mode follows the curve and keeps probing, so the model
can learn from the data the curve produces.
Safety rules and slew limits are applied by the engine afterwards, as for any mode.
"""

from __future__ import annotations

import logging
import math
from collections import deque

import numpy as np

from fancontrol.hardware.base import FanCommand
from fancontrol.model.contrib import ContribModel
from fancontrol.model.thermal import PredictionTracker, ThermalModel
from fancontrol.modes.base import EngineContext, ModeDecision, ModeName
from fancontrol.modes.curve import target_for_temp

logger = logging.getLogger(__name__)

# Observer gains per tick. KX pulls the model state toward the measurement; KC moves
# the offset. With 2 s ticks KC=0.05 gives a ~40 s offset time constant while
# averaging coretemp's 1 C quantisation noise down to ~0.1 C.
OBS_KX = 0.3
OBS_KC = 0.05
TREND_WINDOW_S = 60.0
CONFIDENCE_FLOOR = 0.5
# Once distrusted, the model must recover to this before it governs again (no flapping).
CONFIDENCE_RESUME = 0.65
# Predictions are scored only while the observer offset is settled: moved less than
# SETTLED_C over SETTLED_S. Right after a load step the offset is still converging
# (minutes); scoring then blames the model for the observer's lag.
SETTLED_S = 60.0
SETTLED_C = 0.5
HOT_MARGIN_C = 4.0
# All sockets this far below target -> never louder than the curve (until one reaches target).
COOL_MARGIN_C = 2.0
# Probing needs every socket this far below target to start, and ends at target - 1.
PROBE_HEADROOM_C = 3.0
PROBE_ABORT_C = 1.0
# A fan is "resolved" when its 90 % interval is narrower than this fraction of the
# smallest per-socket total contribution.
PROBE_RESOLVED_FRAC = 0.25


def load_target(load_pct: float, idle: float, busy: float) -> float:
    """Linear target between idle (<= 10 % load) and busy (>= 70 % load)."""
    frac = min(1.0, max(0.0, (load_pct - 10.0) / 60.0))
    return idle + frac * (busy - idle)


# ------------------------------------------------------------------ plants
class LinearPlant:
    """Step-test model: h(u) = G u."""

    kind = "thermal"

    def __init__(self, model: ThermalModel, model_id: int | None) -> None:
        self.m, self.id = model, model_id
        self.fans, self.sockets = model.fans, model.sockets
        self.G = model.g()
        self.tau = np.array(model.tau_s[: model.sockets], dtype=float)

    def h(self, u: np.ndarray) -> np.ndarray:
        return self.G @ u

    def jac(self, u: np.ndarray) -> np.ndarray:
        return self.G

    def rpm(self, i: int, pct: float) -> float:
        return self.m.rpm(i, pct)

    def rpm_slope(self, i: int, pct: float) -> float:
        _, b1, c2 = self.m.rpm_fit[i]
        return b1 + 2 * c2 * pct


class ContribPlant:
    """Statistical contribution model: h(u) = g . 1000/rpm(u)."""

    kind = "contrib"

    def __init__(self, model: ContribModel, model_id: int | None) -> None:
        self.m, self.id = model, model_id
        self.fans, self.sockets = model.fans, model.sockets
        self.tau = np.full(model.sockets, float(model.tau_s))

    def h(self, u: np.ndarray) -> np.ndarray:
        return self.m.fan_term(u)

    def jac(self, u: np.ndarray) -> np.ndarray:
        return self.m.fan_term_jac(u)

    def rpm(self, i: int, pct: float) -> float:
        return self.m.rpm(i, pct)

    def rpm_slope(self, i: int, pct: float) -> float:
        return self.m.rpm_slope(i, pct)


Plant = LinearPlant | ContribPlant


class OptimizedMode:
    name: ModeName = "optimized"

    def __init__(self) -> None:
        self.model: ThermalModel | None = None
        self.model_id: int | None = None
        self.contrib: ContribModel | None = None
        self.contrib_id: int | None = None
        self._plant: Plant | None = None
        self._reset()

    def _reset(self) -> None:
        self._prev_t: float | None = None
        self._x: np.ndarray | None = None  # observer temperature state
        self._c: np.ndarray | None = None  # observer offset
        self._hist: deque[tuple[float, np.ndarray]] = deque()
        self._last_u: np.ndarray | None = None
        self._cool = False  # all sockets below target - COOL_MARGIN_C (with hysteresis)
        self._distrust = False  # confidence fell below the floor (with hysteresis)
        self._c_hist: deque[tuple[float, np.ndarray]] = deque()
        self._plant = None
        self.tracker: PredictionTracker | None = None
        # Probing state (see module docstring, step 5).
        self._probe_fan: int | None = None
        self._probe_until = 0.0
        self._rest_until: float | None = None  # set on the first tick
        self._last_probe_fan: int | None = None
        self.probe_counts: list[int] = []
        self.probe_state = "off"
        self.last_info: dict = {}

    # ------------------------------------------------------------ lifecycle
    def set_model(self, model: ThermalModel | None, model_id: int | None = None) -> None:
        """Step-test model from Learn (used only while no contribution model is usable)."""
        self.model = model
        self.model_id = model_id

    def set_contrib(self, model: ContribModel | None, model_id: int | None = None) -> None:
        """Latest contribution model (refitted in the background every few minutes)."""
        self.contrib = model
        self.contrib_id = model_id

    def unavailable_reason(self, fan_count: int | None = None) -> str | None:
        # Always available: without a usable model it follows the curve and probes,
        # which is how it collects the data the contribution model learns from.
        return None

    def on_enter(self, ctx: EngineContext) -> None:
        self._reset()

    def on_exit(self) -> None:
        self._probe_fan = None

    def plant_reason(self, fan_count: int, socket_count: int) -> str | None:
        """Why no model can govern right now (None = one can)."""
        if self._select_plant(fan_count, socket_count) is not None:
            return None
        if self.contrib is None:
            return "collecting data for the fan contribution model"
        return self.contrib.usable_reason() or "model does not match the hardware"

    def _select_plant(self, fan_count: int, socket_count: int) -> Plant | None:
        c = self.contrib
        if c is not None and c.fans == fan_count and c.sockets <= socket_count and c.usable_reason() is None:
            return ContribPlant(c, self.contrib_id)
        m = self.model
        if m is not None and m.fans == fan_count and m.sockets <= socket_count:
            return LinearPlant(m, self.model_id)
        return None

    def _switch_plant(self, new: Plant | None) -> None:
        """Adopt a new/refitted model without a jump in the commanded duty: shift the
        observer offset so c + h(u) at the last duty is unchanged."""
        old = self._plant
        if old is not None and new is not None and self._c is not None and self._last_u is not None \
                and old.sockets == new.sockets:
            self._c = self._c + old.h(self._last_u) - new.h(self._last_u)
        else:
            self._x = self._c = self._prev_t = None
        self._c_hist.clear()  # the offset was shifted or restarted
        if new is None or old is None or new.kind != old.kind:
            self.tracker = PredictionTracker(new.sockets) if new else None
        elif self.tracker is not None:
            self.tracker.pending.clear()  # predictions of the old fit are not comparable
        self._plant = new

    # --------------------------------------------------------------- decide
    def decide(self, ctx: EngineContext) -> ModeDecision:
        n_f = ctx.fan_count
        curve_pct = self._curve_pct(ctx)
        cfg = ctx.config
        if len(self.probe_counts) != n_f:
            self.probe_counts = [0] * n_f
        if self._rest_until is None:
            self._rest_until = ctx.now + cfg.optimizer.probe_rest_s  # settle before the first probe

        plant = self._select_plant(n_f, len(ctx.snap.sockets))
        if plant is not None and (self._plant is None or (plant.kind, plant.id) != (self._plant.kind, self._plant.id)
                                  or plant.m is not self._plant.m):
            self._switch_plant(plant)
        elif plant is None and self._plant is not None:
            self._switch_plant(None)

        n_s = plant.sockets if plant else len(ctx.snap.sockets)
        temps = [s.temp_c for s in ctx.snap.sockets[:n_s]]
        if not temps or len(temps) < n_s or any(t is None for t in temps):
            # A socket without data cannot be constrained; the curve is the safe answer.
            self._probe_fan = None
            return ModeDecision(command=FanCommand(kind="global_pct", global_pct=curve_pct),
                                note="missing socket temperature; following curve")
        T = np.array(temps, dtype=float)
        loads = np.array([s.load_pct for s in ctx.snap.sockets[:n_s]], dtype=float)
        u_now = np.array(ctx.commanded_pcts if ctx.commanded_pcts else [35] * n_f, dtype=float)[:n_f]

        # Targets from the priority preset.
        idle_t, load_t = cfg.optimizer.targets()
        cap = cfg.safety.auto_at - cfg.optimizer.margin
        targets = np.array([min(cap, load_target(x, idle_t, load_t)) for x in loads])
        hot = bool(np.any(T > targets + HOT_MARGIN_C))
        if np.any(T >= targets):
            self._cool = False
        elif np.all(T < targets - COOL_MARGIN_C):
            self._cool = True  # hysteresis: stays set until a socket reaches its target

        note = None
        preds = None
        info: dict = {}
        if plant is None:
            # No model yet: the curve, plus probing, produces the data to learn from.
            u_opt = np.full(n_f, float(curve_pct))
            note = f"{self.plant_reason(n_f, len(ctx.snap.sockets))}; following curve"
        else:
            tracker = self.tracker
            assert tracker is not None
            # 1. Disturbance observer.
            c = self._observe(ctx.now, T, u_now, plant)
            t_ss_now = c + plant.h(u_now)
            tracker.check(ctx.now, self._level(ctx.now, T), loads)

            # 3. Optimise.
            u_opt, status = self._solve(plant, c, targets, cfg.safety.min_pct)

            # 4. Guard rails. The curve is the proven baseline; the model may only beat it
            # where it is trusted, and may only be louder than it when a CPU needs cooling.
            conf = tracker.confidence()
            if conf < CONFIDENCE_FLOOR:
                self._distrust = True
            elif conf >= CONFIDENCE_RESUME:
                self._distrust = False
            if hot:
                u_opt = np.maximum(u_opt, curve_pct)
                note = "socket well above target; not quieter than curve"
            elif self._distrust:
                # A model that mispredicts cannot be trusted in either direction.
                u_opt = np.full(n_f, float(curve_pct))
                note = "model predictions unreliable; following curve"
            elif self._cool:
                # Every CPU is below target: there is no reason to be louder than the curve.
                # (A wrong model once held fans at ~70 % here, with the CPUs at 45-50 degC.)
                u_opt = np.minimum(u_opt, curve_pct)
            info = {
                "solver": status,
                "confidence": round(conf, 3),
                "offset": [round(float(x), 2) for x in c],
                "t_ss_now": [round(float(x), 2) for x in t_ss_now],
                "pred_err": [round(float(x), 2) for x in tracker.err_ema],
                "checks": tracker.checks,
            }

        # Airflow guard for components without a CPU sensor.
        snap = ctx.snap
        rise = None
        if snap.exhaust_temp is not None and snap.inlet_temp is not None:
            rise = float(snap.exhaust_temp) - float(snap.inlet_temp)
            if rise > cfg.optimizer.exhaust_rise_max:
                u_opt = np.maximum(u_opt, curve_pct)
                note = f"exhaust {rise:.0f} C above inlet; not quieter than curve"

        # 5. Probing.
        u_opt = self._probe(ctx.now, cfg, T, targets, hot, u_opt)
        if self._probe_fan is not None and note is None:
            note = f"probing fan {self._probe_fan + 1} (+{cfg.optimizer.probe_amp_pct}%) to learn its effect"

        pcts = [int(math.ceil(x - 0.25)) for x in u_opt]  # round, biased up (cooler)
        if plant is not None and self._c is not None and self.tracker is not None:
            preds = self._c + plant.h(np.array(pcts, dtype=float))
            if self._observer_settled(ctx.now):
                self.tracker.add(ctx.now, preds, loads)
        self._last_u = u_opt
        self.last_info = {
            **info,
            "plant": plant.kind if plant else None,
            "model_id": self.model_id,
            "contrib_id": self.contrib_id,
            "priority": cfg.optimizer.priority,
            "target_idle": idle_t,
            "target_load": load_t,
            "exhaust_rise": None if rise is None else round(rise, 1),
            "probe": self.probe_payload(ctx.now),
        }
        return ModeDecision(
            command=FanCommand(kind="per_fan", fan_pcts=pcts),
            targets=[round(float(x), 1) for x in targets],
            preds=None if preds is None else [round(float(x), 1) for x in preds],
            note=note,
        )

    def status_payload(self) -> dict:
        return self.last_info

    def probe_payload(self, now: float) -> dict:
        return {
            "state": self.probe_state,
            "fan": self._probe_fan,
            "remaining_s": round(max(0.0, (self._probe_until if self._probe_fan is not None
                                           else (self._rest_until or now)) - now)),
            "counts": list(self.probe_counts),
        }

    # --------------------------------------------------------------- probing
    def _probe(self, now: float, cfg, T: np.ndarray, targets: np.ndarray, hot: bool,
               u: np.ndarray) -> np.ndarray:
        opt = cfg.optimizer
        if not opt.probe:
            self._probe_fan = None
            self.probe_state = "off"
            return u
        if self._probe_fan is not None:
            if now >= self._probe_until or hot or np.any(T >= targets - PROBE_ABORT_C):
                self._probe_fan = None
                self._rest_until = now + opt.probe_rest_s
            else:
                u = u.copy()
                k = self._probe_fan
                u[k] = min(100.0, u[k] + opt.probe_amp_pct)
                return u
        assert self._rest_until is not None
        if now < self._rest_until:
            self.probe_state = "resting"
            return u
        k = self._next_probe_fan(len(u))
        if k is None:
            self.probe_state = "resolved"
            return u
        if hot or not np.all(T < targets - PROBE_HEADROOM_C):
            self.probe_state = "waiting for thermal headroom"
            return u
        self._probe_fan, self._last_probe_fan = k, k
        self._probe_until = now + opt.probe_s
        self.probe_counts[k] += 1
        self.probe_state = "probing"
        u = u.copy()
        u[k] = min(100.0, u[k] + opt.probe_amp_pct)
        logger.info("probing fan %d for %.0fs", k + 1, opt.probe_s)
        return u

    def _next_probe_fan(self, n_f: int) -> int | None:
        """Least-resolved fan (widest interval), not the one probed last; None if all resolved."""
        c = self.contrib
        if c is None or c.fans != n_f:
            # No statistics yet: round robin, fewest probes first.
            order = sorted(range(n_f), key=lambda i: (self.probe_counts[i], i))
            return next((i for i in order if i != self._last_probe_fan), order[0])
        w = c.ci_width()
        scale = float(c.g().sum(axis=1).min())
        if scale > 0 and float(w.max()) < PROBE_RESOLVED_FRAC * scale:
            return None
        w = w.copy()
        if self._last_probe_fan is not None and n_f > 1:
            w[self._last_probe_fan] = -1.0
        return int(np.argmax(w))

    # --------------------------------------------------------------- helpers
    def _observe(self, now: float, T: np.ndarray, u: np.ndarray, plant: Plant) -> np.ndarray:
        """Advance the observer one tick and return the offset estimate c."""
        h = plant.h(u)
        if self._x is None or self._c is None or self._prev_t is None:
            # Start as if the system were at steady state at the current duty.
            self._x = T.copy()
            self._c = T - h
        else:
            dt = min(max(now - self._prev_t, 0.0), 30.0)
            x_pred = self._x + (dt / plant.tau) * (self._c + h - self._x)
            err = T - x_pred
            self._x = x_pred + OBS_KX * err
            self._c = self._c + OBS_KC * err
        self._prev_t = now
        return self._c

    def _observer_settled(self, now: float) -> bool:
        """True if the offset estimate moved less than SETTLED_C over the last SETTLED_S."""
        assert self._c is not None
        self._c_hist.append((now, self._c.copy()))
        while len(self._c_hist) > 1 and self._c_hist[1][0] <= now - SETTLED_S:
            self._c_hist.popleft()
        t0, c0 = self._c_hist[0]
        return now - t0 >= SETTLED_S * 0.9 and float(np.max(np.abs(self._c - c0))) < SETTLED_C

    def _level(self, now: float, T: np.ndarray) -> np.ndarray:
        """Smoothed temperature (60 s linear fit evaluated at now) for model validation."""
        self._hist.append((now, T))
        while self._hist and self._hist[0][0] < now - TREND_WINDOW_S:
            self._hist.popleft()
        if len(self._hist) < 5:
            return T
        t = np.array([h[0] for h in self._hist]) - now
        Y = np.vstack([h[1] for h in self._hist])
        A = np.vstack([t, np.ones_like(t)]).T
        (_, level), *_ = np.linalg.lstsq(A, Y, rcond=None)
        return level

    @staticmethod
    def _curve_pct(ctx: EngineContext) -> int:
        temps = [s.temp_c for s in ctx.snap.sockets if s.temp_c is not None]
        if not temps:
            return 100
        return target_for_temp(int(max(temps)), ctx.config.curve.parsed_points())

    def _solve(self, plant: Plant, c: np.ndarray, targets: np.ndarray,
               min_pct: int) -> tuple[np.ndarray, str]:
        n = plant.fans
        lo, hi = float(min_pct), 100.0
        b = targets - c  # constraint: h(u) <= b
        # Objective scaled to ~1 at 100 % (raw values reach ~1e5 and upset SLSQP's line search).
        scale = 1.0 / max(1e-9, sum((plant.rpm(i, hi) / 1000.0) ** 5 for i in range(n)))

        def noise(u: np.ndarray) -> float:
            return scale * float(sum((plant.rpm(i, u[i]) / 1000.0) ** 5 for i in range(n)))

        def noise_grad(u: np.ndarray) -> np.ndarray:
            g = np.zeros(n)
            for i in range(n):
                g[i] = 5 * (plant.rpm(i, u[i]) / 1000.0) ** 4 * plant.rpm_slope(i, u[i]) / 1000.0
            return scale * g

        full = np.full(n, hi)
        if np.any(plant.h(full) > b + 1e-6):
            return full, "infeasible: target unreachable, all fans 100%"
        if np.all(plant.h(np.full(n, lo)) <= b):
            return np.full(n, lo), "ok (minimum)"
        # Reference: smallest uniform duty that satisfies every constraint.
        uniform = full
        for pct in range(int(lo), 101):
            u = np.full(n, float(pct))
            if np.all(plant.h(u) <= b + 1e-6):
                uniform = u
                break
        x0 = np.clip(self._last_u if self._last_u is not None else np.full(n, 50.0), lo, hi)
        try:
            from scipy.optimize import minimize

            res = minimize(
                noise, x0, jac=noise_grad, method="SLSQP",
                bounds=[(lo, hi)] * n,
                constraints=[{"type": "ineq", "fun": lambda u: b - plant.h(u), "jac": lambda u: -plant.jac(u)}],
                options={"maxiter": 100, "ftol": 1e-9},
            )
            u = np.clip(res.x, lo, hi)
            # SLSQP sometimes stops at the optimum with a precision warning: judge the
            # result itself (meets the targets, quieter than uniform), not the flag.
            if np.all(plant.h(u) <= b + 0.05) and noise(u) <= noise(uniform):
                return u, "ok" if res.success else "ok (solver precision limit)"
        except Exception:
            logger.exception("optimizer failed")
        return uniform, "fallback uniform" if uniform is not full else "fallback 100%"
