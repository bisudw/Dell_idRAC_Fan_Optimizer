"""API tests against the mock backend."""

from __future__ import annotations

import tempfile
import time

import pytest
from fastapi.testclient import TestClient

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
        body = client.get("/api/status").json()
        assert body["is_mock"] is True
        assert body["mode_codes"]["curve"] == 1
        assert body["fan_count"] == 6


def test_websocket_tick_shape(app):
    with TestClient(app) as client:
        time.sleep(1.2)
        with client.websocket_connect("/ws") as ws:
            msg = ws.receive_json()
            assert msg["type"] == "tick"
            assert {"cpu", "fans", "safety", "stale", "mode"} <= msg.keys()
            assert {"temp", "load", "target", "pred"} <= msg["cpu"][0].keys()


def test_history_after_run(app):
    with TestClient(app) as client:
        points = []
        for _ in range(40):
            r = client.get("/api/history", params={"keys": "cpu0_temp,fan0_rpm"})
            assert r.status_code == 200
            points = r.json()["series"][0]["points"]
            if points:
                break
            time.sleep(0.2)
        assert points and len(points[0]) == 2


def test_history_rejects_bad_keys(app):
    with TestClient(app) as client:
        assert client.get("/api/history", params={"keys": "x'; drop table samples;--"}).status_code == 400


def test_invalid_settings_rejected_and_not_persisted(app):
    with TestClient(app) as client:
        r = client.put("/api/settings", json={"overrides": {"curve": {"points": "45:18 40:10"}}})
        assert r.status_code == 422
        assert client.get("/api/settings").json()["overrides"] == {}
        r = client.put("/api/settings", json={"overrides": {"safety": {"min_pct": 20}}})
        assert r.status_code == 200
        assert client.get("/api/settings").json()["config"]["safety"]["min_pct"] == 20


def test_manual_validation(app):
    with TestClient(app) as client:
        assert client.post("/api/manual", json={"global_pct": 150}).status_code == 422
        assert client.post("/api/manual", json={"fans": [50, 50]}).status_code == 400
        assert client.post("/api/manual", json={"global_pct": 40}).status_code == 200
        assert client.get("/api/status").json()["mode"] == "manual"


def test_emergency_returns_to_previous_mode(app):
    with TestClient(app) as client:
        client.post("/api/mode", json={"mode": "idrac_auto"})
        client.post("/api/emergency", json={"active": True})
        assert client.get("/api/status").json()["mode"] == "emergency"
        client.post("/api/emergency", json={"active": False})
        assert client.get("/api/status").json()["mode"] == "idrac_auto"


def test_metrics(app):
    with TestClient(app) as client:
        text = client.get("/metrics").text
        assert "fancontrol_fan_rpm" in text and "fancontrol_safety_trip" in text
