"""Fan noise proxy for metrics, storage, and future optimizer objective."""

from __future__ import annotations

import math

from fancontrol.hardware.base import FanReading

# Reference: single fan at 1000 RPM -> 50*log10(1000) - 150 ≈ 0 dB proxy.
_REF_LINEAR = 10 ** ((50 * math.log10(1000) - 150) / 10)


def per_fan_noise_db(rpm: float) -> float:
    """Relative dB(A) proxy for one fan at ``rpm`` (0 if rpm <= 0)."""
    if rpm <= 0:
        return 0.0
    return 50 * math.log10(rpm) - 150


def combined_noise_db(fans: list[FanReading]) -> float:
    """Log-sum of per-fan linear power: 10*log10(Σ10^(L_i/10))."""
    linear = sum(10 ** (per_fan_noise_db(float(f.rpm)) / 10) for f in fans if f.rpm > 0)
    if linear <= 0:
        return 0.0
    return 10 * math.log10(linear)