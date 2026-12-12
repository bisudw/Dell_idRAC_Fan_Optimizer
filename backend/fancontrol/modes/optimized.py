"""Optimized mode: quietest fan mix that keeps every socket at or below its target.

Per socket s the learned model says
    tau_s * dT_s/dt = c_s + G[s] . u - T_s
where u is fan duty, G the learned influence matrix and c_s an unknown, slowly
varying offset (CPU load, inlet temperature, model bias). A disturbance observer
runs this model forward with the duties actually applied and corrects both its
temperature state and c_s from the measurement error. The steady-state temperature
for any candidate duty is then simply  c_s + G[s] . u  -- no lag mismatch between
"what we measured" and "what we commanded".

(The first design extrapolated T + tau*dT/dt from a 60 s trend fit. That estimate
lags the command by ~30-60 s, the solver kept re-correcting moves it had already
made, and the loop oscillated between 24 % and 100 % in simulation.)

Each tick:
  1. Observer update -> c_s.
  2. Target per socket rises with load: target_idle at idle -> target_load busy.
  3. Solve   min  sum_i (rpm_i(u_i) / 1000)^5          (acoustic power ~ rpm^5)
             s.t. c + G u <= target,  min_pct <= u_i <= 100        (SLSQP)
  4. Guard rails, with the Curve mode's duty as reference:
       socket well above target      -> not quieter than curve
       predictions proven unreliable -> exactly the curve
       every socket below target-2C  -> not louder than curve (until one reaches target)
     So a wrong model can cost cooling headroom or quietness only within the curve's
     envelope, and the safety layer still overrides everything.
Safety rules and slew limits are applied by the engine afterwards, as for any mode.
"""

from __future__ import annotations

import logging
import math
from collections import deque

import numpy as np

from fancontrol.hardware.base import FanCommand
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
HOT_MARGIN_C = 4.0
# All sockets this far below target -> never louder than the curve (until one reaches target).
COOL_MARGIN_C = 2.0


def load_target(load_pct: float, idle: float, busy: float) -> float:
    """Linear target between idle (<= 10 % load) and busy (>= 70 % load)."""
    frac = min(1.0, max(0.0, (load_pct - 10.0) / 60.0))
    return idle + frac * (busy - idle)


class OptimizedMode:
    name: ModeName = "optimized"

    def __init__(self) -> None:
        self.model: ThermalModel | None = None
        self.model_id: int | None = None
        self._reset()

    def _reset(self) -> None:
        self._prev_t: float | None = None
        self._x: np.ndarray | None = None  # observer temperature state
        self._c: np.ndarray | None = None  # observer offset
        self._hist: deque[tuple[float, np.ndarray]] = deque()
        self._last_u: np.ndarray | None = None
        self._cool = False  # all sockets below target - COOL_MARGIN_C (with hysteresis)
        self.tracker = PredictionTracker(self.model.sockets) if self.model else None
        self.last_info: dict = {}

    # ------------------------------------------------------------ lifecycle
    def set_model(self, model: ThermalModel | None, model_id: int | None = None) -> None:
        self.model = model
        self.model_id = model_id
        self._reset()

    def unavailable_reason(self, fan_count: int | None = None) -> str | None:
        if self.model is None:
            return "no learned model; run Learn first"
        if fan_count is not None and self.model.fans != fan_count:
            return "model fan count does not match hardware"
        return None

    def on_enter(self, ctx: EngineContext) -> None:
        self._reset()

    def on_exit(self) -> None:
        pass

    # --------------------------------------------------------------- decide
    def decide(self, ctx: EngineContext) -> ModeDecision:
        model, tracker = self.model, self.tracker
        curve_pct = self._curve_pct(ctx)
        if model is None or tracker is None:
            return ModeDecision(command=FanCommand(kind="global_pct", global_pct=curve_pct), note="no model")

        n_f, n_s = model.fans, model.sockets
        temps = [s.temp_c for s in ctx.snap.sockets[:n_s]]
        if len(temps) < n_s or any(t is None for t in temps):
            # A socket without data cannot be constrained; the curve is the safe answer.
            return ModeDecision(command=FanCommand(kind="global_pct", global_pct=curve_pct),
                                note="missing socket temperature; following curve")
        T = np.array(temps, dtype=float)
        u_now = np.array(ctx.commanded_pcts if ctx.commanded_pcts else [35] * n_f, dtype=float)[:n_f]
        G = model.g()
        cfg = ctx.config

        # 1. Disturbance observer.
        c = self._observe(ctx.now, T, u_now, G, np.array(model.tau_s[:n_s], dtype=float))
        t_ss_now = c + G @ u_now
        level = self._level(ctx.now, T)
        loads = np.array([s.load_pct for s in ctx.snap.sockets[:n_s]], dtype=float)
        tracker.check(ctx.now, level, loads)

        # 2. Targets.
        cap = cfg.safety.auto_at - cfg.optimizer.margin
        targets = np.array([min(cap, load_target(x, cfg.optimizer.target_idle, cfg.optimizer.target_load))
                            for x in loads])

        # 3. Optimise.
        u_opt, status = self._solve(model, G, c, targets, cfg.safety.min_pct)

        # 4. Guard rails. The curve is the proven baseline; the model may only beat it
        # where it is trusted, and may only be louder than it when a CPU needs cooling.
        conf = tracker.confidence()
        note = None
        hot = bool(np.any(T > targets + HOT_MARGIN_C))
        if np.any(T >= targets):
            self._cool = False
        elif np.all(T < targets - COOL_MARGIN_C):
            self._cool = True  # hysteresis: stays set until a socket reaches its target
        if hot:
            u_opt = np.maximum(u_opt, curve_pct)
            note = "socket well above target; not quieter than curve"
        elif conf < CONFIDENCE_FLOOR:
            # A model that mispredicts cannot be trusted in either direction.
            u_opt = np.full(n_f, float(curve_pct))
            note = "model predictions unreliable; following curve"
        elif self._cool:
            # Every CPU is below target: there is no reason to be louder than the curve.
            # (A wrong model once held fans at ~70 % here, with the CPUs at 45-50 degC.)
            u_opt = np.minimum(u_opt, curve_pct)

        pcts = [int(math.ceil(x - 0.25)) for x in u_opt]  # round, biased up (cooler)
        preds = c + G @ np.array(pcts, dtype=float)
        tracker.add(ctx.now, preds, loads)
        self._last_u = u_opt
        self.last_info = {
            "solver": status,
            "confidence": round(conf, 3),
            "offset": [round(float(x), 2) for x in c],
            "t_ss_now": [round(float(x), 2) for x in t_ss_now],
            "pred_err": [round(float(x), 2) for x in tracker.err_ema],
            "checks": tracker.checks,
            "model_id": self.model_id,
        }
        return ModeDecision(
            command=FanCommand(kind="per_fan", fan_pcts=pcts),
            targets=[round(float(x), 1) for x in targets],
            preds=[round(float(x), 1) for x in preds],
            note=note,
        )

    def status_payload(self) -> dict:
        return self.last_info

    # --------------------------------------------------------------- helpers
    def _observe(self, now: float, T: np.ndarray, u: np.ndarray, G: np.ndarray, tau: np.ndarray) -> np.ndarray:
        """Advance the observer one tick and return the offset estimate c."""
        if self._x is None or self._c is None or self._prev_t is None:
            # Start as if the system were at steady state at the current duty.
            self._x = T.copy()
            self._c = T - G @ u
        else:
            dt = min(max(now - self._prev_t, 0.0), 30.0)
            x_pred = self._x + (dt / tau) * (self._c + G @ u - self._x)
            err = T - x_pred
            self._x = x_pred + OBS_KX * err
            self._c = self._c + OBS_KC * err
        self._prev_t = now
        return self._c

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

    def _solve(self, model: ThermalModel, G: np.ndarray, c: np.ndarray, targets: np.ndarray,
               min_pct: int) -> tuple[np.ndarray, str]:
        n = model.fans
        lo, hi = float(min_pct), 100.0
        b = targets - c  # constraint: G u <= b

        def noise(u: np.ndarray) -> float:
            return float(sum((model.rpm(i, u[i]) / 1000.0) ** 5 for i in range(n)))

        def noise_grad(u: np.ndarray) -> np.ndarray:
            g = np.zeros(n)
            for i in range(n):
                _, b1, c2 = model.rpm_fit[i]
                g[i] = 5 * (model.rpm(i, u[i]) / 1000.0) ** 4 * (b1 + 2 * c2 * u[i]) / 1000.0
            return g

        full = np.full(n, hi)
        if np.any(G @ full > b + 1e-6):
            return full, "infeasible: target unreachable, all fans 100%"
        if np.all(G @ np.full(n, lo) <= b):
            return np.full(n, lo), "ok (minimum)"
        x0 = np.clip(self._last_u if self._last_u is not None else np.full(n, 50.0), lo, hi)
        try:
            from scipy.optimize import minimize

            res = minimize(
                noise, x0, jac=noise_grad, method="SLSQP",
                bounds=[(lo, hi)] * n,
                constraints=[{"type": "ineq", "fun": lambda u: b - G @ u, "jac": lambda u: -G}],
                options={"maxiter": 100, "ftol": 1e-7},
            )
            u = np.clip(res.x, lo, hi)
            if res.success and np.all(G @ u <= b + 0.05):
                return u, "ok"
        except Exception:
            logger.exception("optimizer failed")
        # Fallback: smallest uniform duty that satisfies every constraint.
        for pct in range(int(lo), 101):
            u = np.full(n, float(pct))
            if np.all(G @ u <= b + 1e-6):
                return u, "fallback uniform"
        return full, "fallback 100%"
