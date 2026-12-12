"""API smoke tests."""

from __future__ import annotations

import asyncio
import tempfile
import time

import pytest
from fastapi.testclient import TestClient
from httpx import ASGITransport, AsyncClient

from fancontrol.api.app import create_app
from fancontrol.config import AppConfig, HardwareConfig, StorageConfig


@pytest.fixture
def app():
    with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as f:
        db = f.name
    cfg = AppConfig(
        hardware=HardwareConfig(backend="mock", sim_speed=200.0),
        storage=StorageConfig(path=db),
    )
    return create_app(config=cfg)


def test_status_endpoint(app):
    with TestClient(app) as client:
        r = client.get("/api/status")
        assert r.status_code == 200
        body = r.json()
        assert "mode" in body
        assert body["is_mock"] is True
        assert "mode_codes" in body
        assert body["mode_codes"]["curve"] == 1


def test_learn_returns_501(app):
    with TestClient(app) as client:
        r = client.post("/api/learn/start")
        assert r.status_code == 501


def test_websocket_tick_shape(app):
    with TestClient(app) as client:
        time.sleep(1.0)
        with client.websocket_connect("/ws") as ws:
            msg = ws.receive_json()
            assert msg["type"] == "tick"
            assert "cpu" in msg
            assert "fans" in msg
            assert "safety" in msg
            assert msg["cpu"][0]["target"] is None
            assert msg["cpu"][0]["pred"] is None


def test_history_after_run(app):
    with TestClient(app) as client:
        points = []
        for _ in range(30):
            r = client.get("/api/history", params={"keys": "cpu0_temp"})
            assert r.status_code == 200
            points = r.json()["series"][0]["points"]
            if points:
                break
            time.sleep(0.15)
        assert points, "expected history samples from running engine"