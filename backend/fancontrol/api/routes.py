"""REST API under /api. All write endpoints validate input before touching the engine."""

from __future__ import annotations

import re
import time
from typing import Any, Callable, Literal

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field, ValidationError

from fancontrol.engine import Engine
from fancontrol.hardware.mock import MockBackend

# Sample keys are plain identifiers; reject anything else before it reaches SQL.
_KEY_RE = re.compile(r"^[a-z0-9_]{1,40}$")
MAX_KEYS = 40


class ModeRequest(BaseModel):
    mode: Literal["idrac_auto", "curve", "manual", "optimized", "learn"]
    params: dict[str, Any] = Field(default_factory=dict)


class ManualRequest(BaseModel):
    global_pct: int | None = Field(None, ge=0, le=100)
    fans: list[int] | None = None


class EmergencyRequest(BaseModel):
    active: bool


class SimLoadRequest(BaseModel):
    socket: int = Field(ge=0, le=1)
    pct: float | None = Field(None, ge=0, le=100)  # None = back to synthetic workload


class SettingsBody(BaseModel):
    overrides: dict[str, Any] = Field(default_factory=dict)


def _check_keys(raw: str) -> list[str]:
    keys = [k.strip() for k in raw.split(",") if k.strip()]
    if not keys or len(keys) > MAX_KEYS or not all(_KEY_RE.match(k) for k in keys):
        raise HTTPException(400, "invalid keys")
    return keys


def attach_routes(api: APIRouter, get_engine: Callable[[], Engine]) -> None:
    @api.get("/status")
    async def status() -> dict:
        return get_engine().status_dict()

    @api.get("/history")
    async def history(keys: str, from_ts: float | None = None, to_ts: float | None = None,
                      res: Literal["auto", "raw", "1m", "1h"] = "auto", max_points: int = 1500) -> dict:
        key_list = _check_keys(keys)
        max_points = max(50, min(5000, max_points))
        series = await get_engine().storage.query_history(key_list, from_ts, to_ts, res, max_points)
        return {
            "series": [
                {"key": s.key, "points": [[p.ts, p.value] for p in s.points]} for s in series
            ]
        }

    @api.get("/scatter")
    async def scatter(x: str, y: str, c: str | None = None,
                      from_ts: float | None = None, to_ts: float | None = None) -> dict:
        keys = _check_keys(",".join(k for k in (x, y, c) if k))
        to_ts = to_ts or time.time()
        from_ts = from_ts or (to_ts - 3600)
        pts = await get_engine().storage.query_scatter(keys, from_ts, to_ts)
        return {"points": pts}

    @api.post("/mode")
    async def set_mode(body: ModeRequest) -> dict:
        eng = get_engine()
        try:
            mode = await eng.set_mode(body.mode, body.params)
        except (ValueError, TypeError) as e:
            raise HTTPException(400, str(e)) from None
        return {"ok": True, "mode": mode, "note": eng.status_dict()["note"]}

    @api.post("/manual")
    async def manual(body: ManualRequest) -> dict:
        eng = get_engine()
        if body.fans is not None and not all(0 <= p <= 100 for p in body.fans):
            raise HTTPException(400, "fan values must be 0..100")
        if body.fans is None and body.global_pct is None:
            raise HTTPException(400, "give global_pct or fans")
        try:
            await eng.apply_manual(body.global_pct, body.fans)
        except ValueError as e:
            raise HTTPException(400, str(e)) from None
        return {"ok": True}

    @api.post("/emergency")
    async def emergency(body: EmergencyRequest) -> dict:
        await get_engine().set_emergency(body.active)
        return {"ok": True}

    @api.get("/settings")
    async def get_settings() -> dict:
        eng = get_engine()
        stored = await eng.storage.get_setting("overrides")
        return {"config": eng.config.model_dump(), "base": eng.base_config.model_dump(), "overrides": stored or {}}

    @api.put("/settings")
    async def put_settings(body: SettingsBody) -> dict:
        eng = get_engine()
        try:
            cfg = await eng.update_settings(body.overrides)
        except (ValidationError, ValueError) as e:
            raise HTTPException(422, str(e)) from None
        return {"ok": True, "config": cfg.model_dump()}

    @api.get("/events")
    async def events(level: str | None = None, limit: int = 200) -> dict:
        rows = await get_engine().storage.get_events(level, max(1, min(1000, limit)))
        return {"events": rows}

    @api.post("/sim/load")
    async def sim_load(body: SimLoadRequest) -> dict:
        eng = get_engine()
        if not isinstance(eng.hw, MockBackend):
            raise HTTPException(400, "sim/load only available with mock backend")
        eng.hw.set_forced_load(body.socket, body.pct)
        return {"ok": True}
