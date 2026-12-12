"""Load TOML config and expose typed, validated Pydantic settings.

Every limit here is a safety boundary: values arriving from the dashboard are
validated through the same models, so an invalid setting is rejected at the API
instead of crashing the control loop (which would freeze fans at their last speed).
"""

from __future__ import annotations

import tomllib
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field, field_validator, model_validator


class ServerConfig(BaseModel):
    host: str = "0.0.0.0"
    port: int = Field(8080, ge=1, le=65535)


class HardwareConfig(BaseModel):
    backend: Literal["mock", "ipmi"] = "mock"
    ipmitool: str = "ipmitool"
    fan_count: int = Field(6, ge=1, le=8)
    socket_count: int = Field(2, ge=1, le=2)
    sim_speed: float = Field(1.0, gt=0, le=1000)
    # Cache the SDR repository once at startup; `ipmitool -S <file>` makes the R720's
    # slow `sdr type` reads several times faster. Empty string disables caching.
    sdr_cache_path: str = "/tmp/fancontrol-sdr.cache"


class IntervalsConfig(BaseModel):
    fast_s: float = Field(1.0, ge=0.5, le=10)  # coretemp sysfs read (no process spawn)
    # ipmitool fan/temperature/power reads (3 short processes per cycle). Fan failure
    # detection is bounded by safety.fan_stale_after_s, which must be >= 3 * slow_s.
    slow_s: float = Field(5.0, ge=1, le=30)
    control_s: float = Field(2.0, ge=1, le=10)


class SafetyConfig(BaseModel):
    auto_at: float = Field(75, ge=50, le=90)
    back_at: float = Field(68, ge=40, le=88)
    emergency_at: float = Field(85, ge=55, le=95)
    # CPU temperature age limit (coretemp is read every second).
    stale_after_s: float = Field(10, ge=3, le=60)
    # Fan RPM age limit. Separate and longer because IPMI SDR reads on the R720 take
    # seconds each; a single failed read must not hand control back to iDRAC.
    fan_stale_after_s: float = Field(30, ge=10, le=120)
    # After repeated IPMI command failures stay in iDRAC auto this long before retrying.
    ipmi_retry_s: float = Field(60, ge=10, le=3600)
    min_pct: int = Field(15, ge=10, le=60)
    up_step: int = Field(5, ge=1, le=50)
    down_step: int = Field(3, ge=1, le=50)

    @model_validator(mode="after")
    def _ordered(self) -> SafetyConfig:
        if not (self.back_at < self.auto_at < self.emergency_at):
            raise ValueError("require back_at < auto_at < emergency_at")
        return self


def parse_curve(points: str) -> list[tuple[int, int]]:
    """Parse "temp:pct temp:pct ..." into validated, strictly increasing knots."""
    out: list[tuple[int, int]] = []
    for part in points.split():
        try:
            temp_s, pct_s = part.split(":", 1)
            t, p = int(temp_s), int(pct_s)
        except ValueError:
            raise ValueError(f"bad curve point {part!r}, expected TEMP:PCT") from None
        if not 20 <= t <= 100:
            raise ValueError(f"curve temp {t} outside 20..100")
        if not 0 <= p <= 100:
            raise ValueError(f"curve pct {p} outside 0..100")
        out.append((t, p))
    if len(out) < 2:
        raise ValueError("curve needs at least 2 points")
    temps = [t for t, _ in out]
    if temps != sorted(temps) or len(set(temps)) != len(temps):
        raise ValueError("curve temps must be strictly increasing")
    pcts = [p for _, p in out]
    if pcts != sorted(pcts):
        # A curve that lowers fan speed as temperature rises is always a mistake.
        raise ValueError("curve pct must not decrease as temp increases")
    return out


class CurveConfig(BaseModel):
    points: str = "45:18 55:22 65:26 70:36 74:48"

    @field_validator("points")
    @classmethod
    def _valid(cls, v: str) -> str:
        parse_curve(v)
        return v

    def parsed_points(self) -> list[tuple[int, int]]:
        """Return (temp_c, fan_pct) knots; already validated on construction."""
        return parse_curve(self.points)


# Noise-vs-cooling priority -> (CPU target at idle, CPU target under load), degC.
# Higher targets let the governor run fans slower. "custom" uses target_idle/target_load.
PRIORITY_PRESETS: dict[str, tuple[float, float]] = {
    "quiet": (65.0, 70.0),
    "balanced": (60.0, 68.0),
    "performance": (52.0, 65.0),
}


class OptimizerConfig(BaseModel):
    priority: Literal["quiet", "balanced", "performance", "custom"] = "custom"
    target_idle: float = Field(55, ge=35, le=85)
    target_load: float = Field(68, ge=35, le=85)
    margin: float = Field(4, ge=1, le=15)
    # Per-fan probing: one fan at a time briefly faster, so the statistics can tell
    # fans apart that normally move together. Only runs with thermal headroom.
    probe: bool = True
    probe_amp_pct: int = Field(20, ge=5, le=40)
    probe_s: float = Field(360, ge=60, le=1800)
    probe_rest_s: float = Field(360, ge=60, le=7200)
    # Airflow guard for parts without their own sensor here (DIMMs, RAID, NICs):
    # exhaust minus inlet above this -> every fan at least the curve duty.
    exhaust_rise_max: float = Field(20, ge=5, le=40)

    @model_validator(mode="after")
    def _ordered(self) -> OptimizerConfig:
        if self.target_idle > self.target_load:
            raise ValueError("target_idle must be <= target_load")
        return self

    def targets(self) -> tuple[float, float]:
        """Effective (idle, load) CPU targets for the selected priority."""
        return PRIORITY_PRESETS.get(self.priority, (self.target_idle, self.target_load))


class ManualConfig(BaseModel):
    timeout_min: int = Field(60, ge=1, le=1440)


class StorageConfig(BaseModel):
    path: str = "./fancontrol.db"
    # History logging only; control and safety still run every intervals.control_s.
    persist_s: float = Field(10, ge=2, le=300)  # store one sample set every N seconds
    flush_s: float = Field(30, ge=1, le=300)  # batch-commit to disk every N seconds
    raw_keep_days: float = Field(7, ge=1, le=90)  # raw samples; 1-min/1-h rollups keep longer


class AlertsConfig(BaseModel):
    webhook_url: str = ""


class StartupConfig(BaseModel):
    mode: Literal["idrac_auto", "curve", "manual", "optimized", "learn"] = "curve"


class AppConfig(BaseModel):
    server: ServerConfig = Field(default_factory=ServerConfig)
    hardware: HardwareConfig = Field(default_factory=HardwareConfig)
    intervals: IntervalsConfig = Field(default_factory=IntervalsConfig)
    safety: SafetyConfig = Field(default_factory=SafetyConfig)
    curve: CurveConfig = Field(default_factory=CurveConfig)
    optimizer: OptimizerConfig = Field(default_factory=OptimizerConfig)
    manual: ManualConfig = Field(default_factory=ManualConfig)
    storage: StorageConfig = Field(default_factory=StorageConfig)
    alerts: AlertsConfig = Field(default_factory=AlertsConfig)
    startup: StartupConfig = Field(default_factory=StartupConfig)

    @model_validator(mode="after")
    def _cross_checks(self) -> AppConfig:
        s = self.safety
        if self.optimizer.target_load + self.optimizer.margin > s.auto_at:
            raise ValueError("optimizer.target_load + margin must be <= safety.auto_at")
        if self.optimizer.targets()[1] + self.optimizer.margin > s.auto_at:
            raise ValueError(f"optimizer.priority '{self.optimizer.priority}' target + margin "
                             f"must be <= safety.auto_at; lower margin or pick another priority")
        if s.stale_after_s < 2 * self.intervals.fast_s:
            raise ValueError("safety.stale_after_s must be >= 2 * intervals.fast_s")
        if s.fan_stale_after_s < 3 * self.intervals.slow_s:
            raise ValueError("safety.fan_stale_after_s must be >= 3 * intervals.slow_s")
        last_t = self.curve.parsed_points()[-1][0]
        if last_t > s.emergency_at:
            raise ValueError("last curve point must be <= safety.emergency_at")
        return self


def load_config(path: str | Path) -> AppConfig:
    """Load configuration from a TOML file."""
    p = Path(path)
    with p.open("rb") as f:
        data = tomllib.load(f)
    return AppConfig.model_validate(data)


class RuntimeOverrides(BaseModel):
    """Dashboard-persisted overrides merged over the *file* config at runtime.

    Partial sections are allowed (only the given keys change). Validation of the
    merged result happens in `apply()`, via `AppConfig`, so cross-field rules hold.
    """

    safety: dict | None = None
    curve: dict | None = None
    optimizer: dict | None = None
    manual: dict | None = None
    intervals: dict | None = None

    def apply(self, base: AppConfig) -> AppConfig:
        """Return a validated copy of base with overrides applied (raises on invalid)."""
        d = base.model_dump()
        for section in ("safety", "curve", "optimizer", "manual", "intervals"):
            patch = getattr(self, section)
            if patch:
                unknown = set(patch) - set(d[section])
                if unknown:
                    raise ValueError(f"unknown {section} keys: {sorted(unknown)}")
                d[section] = {**d[section], **patch}
        return AppConfig.model_validate(d)
