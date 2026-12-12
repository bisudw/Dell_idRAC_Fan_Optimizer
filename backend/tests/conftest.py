"""Shared pytest fixtures."""

from __future__ import annotations

import tempfile
from pathlib import Path

import pytest

from fancontrol.config import AppConfig, HardwareConfig, StorageConfig
from fancontrol.collector import Collector
from fancontrol.engine import Engine
from fancontrol.hardware.mock import MockBackend
from fancontrol.storage import Storage


@pytest.fixture
def config() -> AppConfig:
    return AppConfig(
        hardware=HardwareConfig(backend="mock", fan_count=6, socket_count=2, sim_speed=50.0),
        storage=StorageConfig(path=":memory:"),
    )


@pytest.fixture
def temp_db() -> str:
    with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as f:
        return f.name


@pytest.fixture
async def engine(temp_db: str) -> Engine:
    cfg = AppConfig(
        hardware=HardwareConfig(backend="mock", fan_count=6, socket_count=2, sim_speed=100.0),
        storage=StorageConfig(path=temp_db),
    )
    hw = MockBackend(cfg.hardware)
    storage = Storage(cfg.storage.path)
    collector = Collector(hw, cfg.intervals)
    eng = Engine(cfg, hw, storage, collector)
    await eng.start()
    yield eng
    await eng.stop()