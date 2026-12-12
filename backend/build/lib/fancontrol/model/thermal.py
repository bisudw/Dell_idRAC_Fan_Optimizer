"""Learned thermal model: which fan cools which socket, how much and how fast.

Model (per socket s, around the operating point u0):
    T_ss[s](u) = T_ss[s](u0) + sum_i G[s][i] * (u[i] - u0[i])
G is in degC per % duty (negative = cooling). It comes from step tests in Learn
mode; `PredictionTracker` checks it against reality while the optimizer runs.
"""

from __future__ import annotations

import math
import time
from collections import deque
from dataclasses import asdict, dataclass, field
from typing import Any

import numpy as np

# Clamp for any learned/adapted gain. Real R720 values are around -0.02..-0.15 C/%.
G_MIN = -1.0
G_MAX = 0.0


@dataclass
class StepFit:
    """First-order-plus-dead-time fit of one socket's response to one fan step."""

    gain: float  # degC per % duty
    tau_s: float | None
    dead_s: float | None
    delta_c: float  # steady-state temperature change observed
    r2: float | None = None


@dataclass
class ThermalModel:
    sockets: int
    fans: int
    G: list[list[float]]  # [socket][fan]
    tau_s: list[float]  # effective time constant per socket
    base_pct: float
    # Per fan quadratic PWM->RPM fit: rpm = a + b*pct + c*pct^2
    rpm_fit: list[list[float]]
    # fan_map[i] = index of the RPM sensor that responded to IPMI fan index i
    fan_map: list[int]
    created_ts: float = field(default_factory=time.time)
    inlet_c: float | None = None
    quality: dict[str, Any] = field(default_factory=dict)
    steps: list[list[dict[str, Any]]] = field(default_factory=list)  # [fan][socket] StepFit dicts

    # ---------------------------------------------------------------- queries
    def g(self) -> np.ndarray:
        return np.asarray(self.G, dtype=float)

    def rpm(self, fan: int, pct: float) -> float:
        a, b, c = self.rpm_fit[fan]
        return max(0.0, a + b * pct + c * pct * pct)

    def predict_delta(self, du: np.ndarray) -> np.ndarray:
        """Steady-state temperature change per socket for a duty change `du`."""
        return self.g() @ du

    # ---------------------------------------------------------- persistence
    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> ThermalModel:
        return cls(**d)


def first_order_response(t: np.ndarray, k: float, tau: float, dead: float) -> np.ndarray:
    """y(t) = k * (1 - exp(-(t - dead) / tau)) for t > dead, else 0."""
    x = np.clip(t - dead, 0.0, None)
    return k * (1.0 - np.exp(-x / max(tau, 1e-6)))


def fit_step(t: np.ndarray, y: np.ndarray, step_pct: float, baseline: float, final: float) -> StepFit:
    """Fit a first-order-plus-dead-time model to a temperature step response.

    `y` is the raw temperature; `baseline`/`final` are steady means before/after.
    Falls back to the steady-state delta alone if the curve fit fails or is poor
    (coretemp's 1 degC resolution makes small steps noisy).
    """
    delta = final - baseline
    gain = delta / step_pct if step_pct else 0.0
    if len(t) < 8 or abs(delta) < 0.3:
        return StepFit(gain=gain, tau_s=None, dead_s=None, delta_c=delta)
    try:
        from scipy.optimize import curve_fit

        t0 = t - t[0]
        yy = y - baseline
        span = float(t0[-1]) or 1.0
        p0 = (delta, span / 4, min(5.0, span / 10))
        bounds = ([min(delta * 2, 0) - 0.1, 1.0, 0.0], [max(delta * 2, 0) + 0.1, span * 2, span / 2])
        popt, _ = curve_fit(first_order_response, t0, yy, p0=p0, bounds=bounds, maxfev=4000)
        resid = yy - first_order_response(t0, *popt)
        ss_tot = float(np.sum((yy - yy.mean()) ** 2)) or 1e-9
        r2 = 1.0 - float(np.sum(resid**2)) / ss_tot
        return StepFit(gain=gain, tau_s=float(popt[1]), dead_s=float(popt[2]), delta_c=delta, r2=r2)
    except Exception:
        return StepFit(gain=gain, tau_s=None, dead_s=None, delta_c=delta)


def fit_tau_pooled(responses: list[tuple[np.ndarray, np.ndarray]]) -> tuple[float, float] | None:
    """Fit one (tau, dead time) to several normalised step responses of one socket.

    Each response is (t from step start, y scaled so 0 = start level, 1 = final level).
    A single step with a ~1 degC change on a 1 degC sensor gives a poor fit; pooling
    all steps of the socket averages the quantisation noise out. Returns None if
    there is too little data or the fit fails.
    """
    if not responses:
        return None
    t = np.concatenate([r[0] for r in responses])
    y = np.concatenate([r[1] for r in responses])
    if len(t) < 20:
        return None
    try:
        from scipy.optimize import curve_fit

        span = float(t.max()) or 1.0
        popt, _ = curve_fit(lambda x, tau, dead: first_order_response(x, 1.0, tau, dead), t, y,
                            p0=(min(60.0, span / 4), 2.0), bounds=([1.0, 0.0], [span, span / 2]), maxfev=4000)
        return float(popt[0]), float(popt[1])
    except Exception:
        return None


def fit_rpm_curve(pcts: list[float], rpms: list[float]) -> list[float]:
    """Least-squares quadratic rpm(pct); falls back to linear when ill-conditioned."""
    x = np.asarray(pcts, dtype=float)
    y = np.asarray(rpms, dtype=float)
    if len(x) >= 4:
        c2, c1, c0 = np.polyfit(x, y, 2)
        return [float(c0), float(c1), float(c2)]
    if len(x) >= 2:
        c1, c0 = np.polyfit(x, y, 1)
        return [float(c0), float(c1), 0.0]
    return [1800.0, 120.0, 0.0]


class PredictionTracker:
    """Validates the model by checking its predictions against reality later.

    Each tick the optimizer predicts the steady-state temperature its chosen duty
    will produce. `horizon_s` later (about 2-3 time constants) the measured
    steady-state estimate is compared with that prediction. Pairs where CPU load
    moved in between are skipped: the model predicts the effect of fans, not of
    workload. Confidence is derived from the running mean absolute error.

    (Per-tick recursive least squares on G was tried first and rejected: the
    smoothed temperature lags fan changes by ~30 s, so RLS learned that fans barely
    cool and the controller over-cooled. Model bias is handled by the integral trim.)
    """

    def __init__(self, sockets: int, horizon_s: float = 120.0, max_load_change: float = 10.0) -> None:
        self.horizon = horizon_s
        self.max_load_change = max_load_change
        self.pending: deque[tuple[float, np.ndarray, np.ndarray]] = deque()
        self.err_ema = np.zeros(sockets)
        self.checks = 0

    def add(self, now: float, pred: np.ndarray, load: np.ndarray) -> None:
        self.pending.append((now, pred.copy(), load.copy()))

    def check(self, now: float, t_ss: np.ndarray, load: np.ndarray) -> None:
        while self.pending and self.pending[0][0] <= now - self.horizon:
            _, pred, load0 = self.pending.popleft()
            if float(np.max(np.abs(load - load0))) > self.max_load_change:
                continue
            self.err_ema = 0.95 * self.err_ema + 0.05 * np.abs(t_ss - pred)
            self.checks += 1

    def confidence(self) -> float:
        """1.0 = predictions within ~0.5 C, 0.0 = off by >= 4 C. Neutral until checked."""
        if self.checks < 10:
            return 1.0
        worst = float(np.max(self.err_ema))
        return max(0.0, min(1.0, 1.0 - (worst - 0.5) / 3.5)) if math.isfinite(worst) else 0.0
