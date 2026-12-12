"""Load TOML config and expose typed Pydantic settings."""

from __future__ import annotations

import tomllib
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field


class ServerConfig(BaseModel):
    host: str = "0.0.0.0"
    port: int = 8080


class HardwareConfig(BaseModel):
    backend: Literal["mock", "ipmi"] = "mock"
    ipmitool: str = "ipmitool"
    fan_count: int = 6
    socket_count: int = 2
    sim_speed: float = 1.0


class IntervalsConfig(BaseModel):
    fast_s: float = 1.0
    slow_s: float = 3.0
    control_s: float = 2.0


class SafetyConfig(BaseModel):
    auto_at: float = 75
    back_at: float = 68
    emergency_at: float = 85
    stale_after_s: float = 10
    min_pct: int = 15
    up_step: int = 5
    down_step: int = 3


class CurveConfig(BaseModel):
    points: str = "45:18 55:22 65:26 70:36 74:48"

    def parsed_points(self) -> list[tuple[int, int]]:
        """Return sorted (temp_c, fan_pct) pairs from the curve string."""
        out: list[tuple[int, int]] = []
        for part in self.points.split():
            temp_s, pct_s = part.split(":", 1)
            out.append((int(temp_s), int(pct_s)))
        out.sort(key=lambda p: p[0])
        return out


class OptimizerConfig(BaseModel):
    target_idle: float = 55
    target_load: float = 68
    margin: float = 4


class ManualConfig(BaseModel):
    timeout_min: int = 60


class StorageConfig(BaseModel):
    path: str = "./fancontrol.db"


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


def load_config(path: str | Path) -> AppConfig:
    """Load configuration from a TOML file."""
    p = Path(path)
    with p.open("rb") as f:
        data = tomllib.load(f)
    return AppConfig.model_validate(data)


class RuntimeOverrides(BaseModel):
    """Dashboard-persisted overrides merged over file config at runtime."""

    safety: SafetyConfig | None = None
    curve: CurveConfig | None = None
    optimizer: OptimizerConfig | None = None
    manual: ManualConfig | None = None
    intervals: IntervalsConfig | None = None

    def apply(self, base: AppConfig) -> AppConfig:
        """Return a copy of base with overrides applied."""
        d = base.model_dump()
        if self.safety:
            d["safety"] = {**d["safety"], **self.safety.model_dump(exclude_none=True)}
        if self.curve:
            d["curve"] = {**d["curve"], **self.curve.model_dump(exclude_none=True)}
        if self.optimizer:
            d["optimizer"] = {
                **d["optimizer"],
                **self.optimizer.model_dump(exclude_none=True),
            }
        if self.manual:
            d["manual"] = {**d["manual"], **self.manual.model_dump(exclude_none=True)}
        if self.intervals:
            d["intervals"] = {
                **d["intervals"],
                **self.intervals.model_dump(exclude_none=True),
            }
        return AppConfig.model_validate(d)