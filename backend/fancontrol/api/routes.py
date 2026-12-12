"""REST API under /api."""

from __future__ import annotations

import time
from typing import Any, Literal

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from fancontrol.config import RuntimeOverrides
from fancontrol.engine import Engine
from fancontrol.hardware.mock import MockBackend
from fancontrol.storage import HistorySeries

class ModeRequest(BaseModel):
    mode: Literal["idrac_auto", "curve", "manual", "optimized", "learn"]
    params: dict[str, Any] = Field(default_factory=dict)


class ManualRequest(BaseModel):
    global_pct: int | None = None
    fans: list[int] | None = None


class EmergencyRequest(BaseModel):
    active: bool


class SimLoadRequest(BaseModel):
    socket: int
    pct: float


class SettingsBody(BaseModel):
    overrides: dict[str, Any] = Field(default_factory=dict)


def attach_routes(api: APIRouter, get_engine) -> None:
    @api.get("/status")
    async def status() -> dict:
        return get_engine().status_dict()

    @api.get("/history")
    async def history(
        keys: str,
        from_ts: float | None = None,
        to_ts: float | None = None,
        res: str = "auto",
    ) -> dict:
        key_list = [k.strip() for k in keys.split(",") if k.strip()]
        series = await get_engine().storage.query_history(key_list, from_ts, to_ts, res)
        return {
            "series": [
                {"key": s.key, "points": [{"ts": p.ts, "value": p.value} for p in s.points]}
                for s in series
            ]
        }

    @api.get("/scatter")
    async def scatter(
        x: str,
        y: str,
        from_ts: float | None = None,
        to_ts: float | None = None,
    ) -> dict:
        to_ts = to_ts or time.time()
        from_ts = from_ts or (to_ts - 3600)
        pts = await get_engine().storage.query_scatter(x, y, from_ts, to_ts)
        return {"points": [{"x": a, "y": b} for a, b in pts]}

    @api.post("/mode")
    async def set_mode(body: ModeRequest) -> dict:
        eng = get_engine()
        await eng.set_mode(body.mode, body.params)
        return {"ok": True, "mode": eng._effective_mode}

    @api.post("/manual")
    async def manual(body: ManualRequest) -> dict:
        eng = get_engine()
        await eng.apply_manual(body.global_pct, body.fans)
        return {"ok": True}

    @api.post("/emergency")
    async def emergency(body: EmergencyRequest) -> dict:
        await get_engine().set_emergency(body.active)
        return {"ok": True}

    @api.get("/settings")
    async def get_settings() -> dict:
        eng = get_engine()
        stored = await eng.storage.get_all_settings()
        return {"config": eng.config.model_dump(), "stored": stored}

    @api.put("/settings")
    async def put_settings(body: SettingsBody) -> dict:
        eng = get_engine()
        await eng.storage.put_setting("overrides", body.overrides)
        ov = RuntimeOverrides.model_validate(body.overrides)
        eng.config = ov.apply(eng.config)
        eng.safety.update_config(eng.config.safety)
        return {"ok": True}

    @api.get("/model")
    async def get_model() -> dict:
        raise HTTPException(501, "Learn/optimized models not available in this phase")

    @api.get("/models")
    async def list_models() -> dict:
        raise HTTPException(501, "Learn/optimized models not available in this phase")

    @api.post("/models/{model_id}/activate")
    async def activate_model(model_id: int) -> dict:
        raise HTTPException(501, "Learn/optimized models not available in this phase")

    @api.post("/learn/start")
    async def learn_start() -> dict:
        raise HTTPException(501, "Learn mode not available in this phase")

    @api.post("/learn/cancel")
    async def learn_cancel() -> dict:
        raise HTTPException(501, "Learn mode not available in this phase")

    @api.get("/learn/status")
    async def learn_status() -> dict:
        raise HTTPException(501, "Learn mode not available in this phase")

    @api.get("/experiments")
    async def list_experiments() -> dict:
        raise HTTPException(501, "Experiments not available in this phase")

    @api.post("/experiments")
    async def create_experiment() -> dict:
        raise HTTPException(501, "Experiments not available in this phase")

    @api.get("/experiments/{exp_id}")
    async def get_experiment(exp_id: int) -> dict:
        raise HTTPException(501, "Experiments not available in this phase")

    @api.post("/experiments/{exp_id}/cancel")
    async def cancel_experiment(exp_id: int) -> dict:
        raise HTTPException(501, "Experiments not available in this phase")

    @api.get("/events")
    async def events(level: str | None = None, limit: int = 100) -> dict:
        rows = await get_engine().storage.get_events(level, limit)
        return {"events": rows}

    @api.post("/sim/load")
    async def sim_load(body: SimLoadRequest) -> dict:
        eng = get_engine()
        if not isinstance(eng.hw, MockBackend):
            raise HTTPException(400, "sim/load only available with mock backend")
        eng.hw.set_forced_load(body.socket, body.pct)
        return {"ok": True}