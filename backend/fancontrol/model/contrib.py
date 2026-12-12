"""Statistical per-fan contribution model, fitted from normal operating data.

Per socket s (steady state):

    T_s - T_inlet = a_s + b_s * load_s + sum_i g_si * psi(rpm_i),   psi(rpm) = 1000 / rpm

g_si >= 0 is how strongly fan i's airflow sets socket s's temperature. 1/rpm is the
air energy balance (temperature rise = heat / mass flow, flow ~ rpm). It has strong
diminishing returns: 4000 -> 5000 rpm cools 5x more than 9000 -> 14000 rpm, so the
governor slows fans that are past their useful range. On the first real R720 it beat
(rpm)^0.8 on fit (R2 0.43/0.68 vs 0.37/0.58) and on both ends of the measured range
(23 -> 15 %: +4.6/+5.1 C predicted, +5.0/+4.4 observed). Dynamics: the CPU follows
airflow and load with a first-order lag, so the regressors are low-pass filtered with
tau, and tau itself is chosen by best fit.

Fitting is bounded least squares on all stored samples, with a 10-minute block
bootstrap for 90 % confidence intervals. Fans that always move together cannot be
told apart by any statistics: the interval width shows that, and the probing in
Optimized mode (one fan at a time, briefly faster) supplies the missing contrast.

Fan index i is the IPMI fan index; RPM sensor i is assumed to be fan i (true on the
R720; Learn's fan_map check confirmed identity on the first real machine).
"""

from __future__ import annotations

import logging
import time
from dataclasses import asdict, dataclass, field
from typing import Any

import numpy as np

logger = logging.getLogger(__name__)

MIN_RPM = 500.0  # floor inside psi so a stopped/failed fan cannot divide by zero
TAU_GRID_S = (45.0, 60.0, 90.0, 120.0, 180.0)
GAP_S = 60.0  # a longer gap between samples restarts the lag filters
WARMUP_S = 300.0  # samples this soon after a gap are not fitted (filters not settled)
BOOT_ROUNDS = 100
BLOCK_S = 600.0
MIN_ROWS = 120  # ~20 min of 10 s samples
# Plausibility gates for governing (first real R720: span 11-12 C, scatter 1.5-2.3 C).
MAX_SPAN_C = 30.0
MAX_RESID_SD_C = 4.0
# Fallback R720 PWM->RPM line (measured: 15 % -> 4320, 23 % -> 5580, 100 % -> 17040).
FALLBACK_RPM = (2100.0, 150.0, 0.0)


def psi(rpm: np.ndarray | float) -> np.ndarray | float:
    """Airflow resistance proxy: 1000 / rpm (krpm^-1)."""
    return 1000.0 / np.maximum(np.asarray(rpm, dtype=float), MIN_RPM)


@dataclass
class SocketFit:
    a: float
    b: float  # degC per % load
    g: list[float]  # cooling contribution per fan
    g_lo: list[float]  # 90 % confidence interval
    g_hi: list[float]
    r2: float
    resid_sd: float


@dataclass
class ContribModel:
    sockets: int
    fans: int
    tau_s: float
    fits: list[SocketFit]
    rpm_fit: list[list[float]]  # per fan: rpm = c0 + c1*pct + c2*pct^2
    exhaust_rise_p50: float | None  # typical exhaust - inlet, for the airflow guard
    n_rows: int
    span_h: float
    fitted_ts: float = field(default_factory=time.time)

    # ------------------------------------------------------------ prediction
    def g(self) -> np.ndarray:
        return np.array([f.g for f in self.fits], dtype=float)

    def ci_width(self) -> np.ndarray:
        """Per fan: widest 90 % interval over sockets (how unresolved the fan still is)."""
        lo = np.array([f.g_lo for f in self.fits]); hi = np.array([f.g_hi for f in self.fits])
        return (hi - lo).max(axis=0)

    def rpm(self, fan: int, pct: float) -> float:
        c0, c1, c2 = self.rpm_fit[fan]
        return float(c0 + c1 * pct + c2 * pct * pct)

    def rpm_slope(self, fan: int, pct: float) -> float:
        _, c1, c2 = self.rpm_fit[fan]
        return float(c1 + 2 * c2 * pct)

    def fan_term(self, u: np.ndarray) -> np.ndarray:
        """Temperature (above inlet) per socket caused by the airflow at duty u.
        Falls as fans speed up; only differences between two u are meaningful."""
        p = np.array([psi(self.rpm(i, u[i])) for i in range(self.fans)])
        return self.g() @ p

    def fan_term_jac(self, u: np.ndarray) -> np.ndarray:
        """d fan_term / d u, shape (sockets, fans); all entries <= 0."""
        d = np.zeros(self.fans)
        for i in range(self.fans):
            r = self.rpm(i, u[i])
            if r > MIN_RPM:
                d[i] = -1000.0 / (r * r) * self.rpm_slope(i, u[i])
        return self.g() * d[None, :]

    def shares(self) -> np.ndarray:
        """Per socket: each fan's fraction of the total contribution (rows sum to 1)."""
        g = self.g()
        tot = g.sum(axis=1, keepdims=True)
        return np.divide(g, tot, out=np.zeros_like(g), where=tot > 0)

    def usable_reason(self) -> str | None:
        """None if the governor may use the model, else why not."""
        if self.n_rows < MIN_ROWS:
            return "not enough data yet"
        lo_u, hi_u = np.full(self.fans, 15.0), np.full(self.fans, 100.0)
        span = self.fan_term(lo_u) - self.fan_term(hi_u)
        for s in range(self.sockets):
            # 15 % -> 100 % on every fan must be predicted to cool each CPU by >= 2 C,
            # else the model has not identified any cooling and would demand 100 %.
            if span[s] < 2.0:
                return f"no fan cooling identified for CPU{s + 1} yet"
            # Real R720: ~10-15 C. Far more means the fit explains other effects with fans.
            if span[s] > MAX_SPAN_C:
                return f"implausible fan effect for CPU{s + 1} ({span[s]:.0f} C from 15 to 100 %)"
            if self.fits[s].resid_sd > MAX_RESID_SD_C:
                return f"fit too noisy for CPU{s + 1} (+/-{self.fits[s].resid_sd:.1f} C)"
        return None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> ContribModel:
        d = dict(d)
        d["fits"] = [SocketFit(**f) for f in d["fits"]]
        return cls(**d)


# ---------------------------------------------------------------- fitting
def _segments(dt: np.ndarray) -> list[tuple[int, int]]:
    """[start, end) index ranges without a gap > GAP_S inside."""
    cuts = np.flatnonzero(dt > GAP_S)
    edges = [0, *cuts.tolist(), len(dt)]
    return [(a, b) for a, b in zip(edges[:-1], edges[1:]) if b > a]


def _lag(x: np.ndarray, dt: np.ndarray, tau: float, segs: list[tuple[int, int]] | None = None) -> np.ndarray:
    """First-order low-pass, restarted (y = x) after every gap. Within a segment the
    sample interval is nearly constant (persist_s), so its mean is used: this allows
    a vectorised IIR filter (lfilter) instead of a Python loop."""
    from scipy.signal import lfilter

    y = np.empty_like(x, dtype=float)
    for a_i, b_i in segs if segs is not None else _segments(dt):
        seg = x[a_i:b_i]
        step = float(np.mean(dt[a_i + 1:b_i])) if b_i - a_i > 1 else 0.0
        a = 1.0 - np.exp(-step / tau)
        # y[k] = (1-a) y[k-1] + a x[k], with y[0] = x[0]
        y[a_i:b_i], _ = lfilter([a], [1.0, -(1.0 - a)], seg, zi=[(1.0 - a) * seg[0]])
    return y


def _warm_mask(ts: np.ndarray, dt: np.ndarray) -> np.ndarray:
    """False for samples within WARMUP_S after the start or after a gap."""
    seg_id = np.cumsum(dt > GAP_S)
    starts = ts[np.r_[0, np.flatnonzero(dt > GAP_S)]]
    return ts - starts[seg_id] >= WARMUP_S


def _bounded_ls(XtX: np.ndarray, Xty: np.ndarray, lo: list[float], hi: list[float]) -> np.ndarray:
    """Bounded least squares from the normal equations.
    ||y - X b||^2 = ||R b - z||^2 + const with R'R = X'X and R'z = X'y, so solving the
    small (p x p) system gives the same b as the full (n x p) one, at a fraction of the cost."""
    from scipy.optimize import lsq_linear

    p = XtX.shape[0]
    A = XtX + np.eye(p) * 1e-10 * max(1.0, float(np.trace(XtX)))
    try:
        L = np.linalg.cholesky(A)
    except np.linalg.LinAlgError:  # rank deficient (e.g. a fan never moved): use eigen root
        w, V = np.linalg.eigh(A)
        L = V * np.sqrt(np.maximum(w, 0.0))
    z = np.linalg.lstsq(L, Xty, rcond=None)[0]
    return lsq_linear(L.T, z, bounds=(lo, hi)).x


def _fit_rpm(pct: np.ndarray, rpm: np.ndarray) -> list[float]:
    """Quadratic rpm(pct) from samples where the command was steady."""
    if len(pct) < 10 or np.ptp(pct) < 10:
        return list(FALLBACK_RPM)
    if np.ptp(pct) >= 40:
        c2, c1, c0 = np.polyfit(pct, rpm, 2)
    else:
        c1, c0 = np.polyfit(pct, rpm, 1)
        c2 = 0.0
    if c1 + 2 * c2 * 100 <= 0 or c1 <= 0:  # rpm must rise with duty over 0..100 %
        c1, c0 = np.polyfit(pct, rpm, 1)
        c2 = 0.0
        if c1 <= 0:
            return list(FALLBACK_RPM)
    return [float(c0), float(c1), float(c2)]


def fit_contrib(rows: dict[str, np.ndarray], fans: int, sockets: int, rng_seed: int = 0) -> ContribModel | None:
    """Fit from aligned sample arrays (one entry per stored sample set).

    `rows` keys: ts, inlet_temp, cpu{s}_temp, cpu{s}_load, fan{i}_rpm, fan{i}_cmd_pct
    and optionally exhaust_temp. Returns None if there is too little data.
    """
    required = ["ts", "inlet_temp"] + [f"cpu{s}_{k}" for s in range(sockets) for k in ("temp", "load")] \
        + [f"fan{i}_rpm" for i in range(fans)]
    if any(k not in rows for k in required):
        return None
    R = {k: np.asarray(v, dtype=float) for k, v in rows.items()}
    # Drop incomplete rows; the time gap they leave restarts the lag filters.
    ok = np.all([np.isfinite(R[k]) for k in required], axis=0)
    order = np.argsort(R["ts"][ok])
    R = {k: v[ok][order] for k, v in R.items()}
    ts = R["ts"]
    n = len(ts)
    if n < MIN_ROWS:
        return None
    dt = np.diff(ts, prepend=ts[0])
    warm = _warm_mask(ts, dt)
    if warm.sum() < MIN_ROWS:
        return None

    psis = np.column_stack([psi(R[f"fan{i}_rpm"]) for i in range(fans)])
    segs = _segments(dt)
    rng = np.random.default_rng(rng_seed)
    lo = [-np.inf, 0.0] + [0.0] * fans
    hi = [np.inf] * (2 + fans)
    lagged: dict[float, np.ndarray] = {}  # tau -> lagged fan features (shared by sockets)

    def design(s: int, tau: float) -> tuple[np.ndarray, np.ndarray]:
        if tau not in lagged:
            lagged[tau] = np.column_stack([_lag(psis[:, i], dt, tau, segs) for i in range(fans)])
        X = np.column_stack([np.ones(n), _lag(R[f"cpu{s}_load"], dt, tau, segs), lagged[tau]])[warm]
        y = (R[f"cpu{s}_temp"] - R["inlet_temp"])[warm]
        return X, y

    # One tau for all sockets: the one with the lowest total residual.
    best_tau, best_sse = TAU_GRID_S[0], np.inf
    for tau in TAU_GRID_S:
        sse = 0.0
        for s in range(sockets):
            X, y = design(s, tau)
            beta = _bounded_ls(X.T @ X, X.T @ y, lo, hi)
            sse += float(np.sum((y - X @ beta) ** 2))
        if sse < best_sse:
            best_tau, best_sse = tau, sse

    fits: list[SocketFit] = []
    ts_w = ts[warm]
    blk_id = ((ts_w - ts_w[0]) // BLOCK_S).astype(int)
    blocks = [np.flatnonzero(blk_id == b) for b in np.unique(blk_id)]
    for s in range(sockets):
        X, y = design(s, best_tau)
        beta = _bounded_ls(X.T @ X, X.T @ y, lo, hi)
        resid = y - X @ beta
        r2 = 1.0 - float(resid.var()) / float(y.var()) if y.var() > 0 else 0.0
        boots = []
        if len(blocks) >= 3:
            # Block bootstrap on per-block normal equations: a resample is a weighted
            # sum of block Gram matrices (weight = times the block was drawn).
            gram = np.array([X[b].T @ X[b] for b in blocks])
            xty = np.array([X[b].T @ y[b] for b in blocks])
            for _ in range(BOOT_ROUNDS):
                w = np.bincount(rng.integers(0, len(blocks), len(blocks)), minlength=len(blocks)).astype(float)
                boots.append(_bounded_ls(np.tensordot(w, gram, 1), w @ xty, lo, hi)[2:])
        if boots:
            g_lo, g_hi = np.percentile(np.array(boots), [5, 95], axis=0)
        else:  # too short to judge: say so with an open interval
            g_lo, g_hi = np.zeros(fans), np.full(fans, 10.0)
        fits.append(SocketFit(a=float(beta[0]), b=float(beta[1]), g=[float(v) for v in beta[2:]],
                              g_lo=[float(v) for v in g_lo], g_hi=[float(v) for v in g_hi],
                              r2=r2, resid_sd=float(resid.std())))

    # PWM->RPM per fan from samples whose command did not change since the last sample.
    rpm_fit = []
    for i in range(fans):
        cmd = R.get(f"fan{i}_cmd_pct")
        if cmd is None:
            rpm_fit.append(list(FALLBACK_RPM))
            continue
        steady = np.r_[False, np.diff(cmd) == 0] & np.isfinite(cmd)
        rpm_fit.append(_fit_rpm(cmd[steady], R[f"fan{i}_rpm"][steady]))

    ex = R.get("exhaust_temp")
    ex_p50 = float(np.nanmedian(ex - R["inlet_temp"])) if ex is not None and np.isfinite(ex).any() else None
    return ContribModel(sockets=sockets, fans=fans, tau_s=best_tau, fits=fits, rpm_fit=rpm_fit,
                        exhaust_rise_p50=ex_p50, n_rows=int(warm.sum()),
                        span_h=float((ts[-1] - ts[0]) / 3600.0))


def contrib_keys(fans: int, sockets: int) -> list[str]:
    keys = ["inlet_temp", "exhaust_temp"]
    keys += [f"cpu{s}_{k}" for s in range(sockets) for k in ("temp", "load")]
    keys += [f"fan{i}_{k}" for i in range(fans) for k in ("rpm", "cmd_pct")]
    return keys
