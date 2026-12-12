"""REST API under /api. All write endpoints validate input before touching the engine."""

from __future__ import annotations

import re
import time
from typing import Any, Callable, Literal

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field, ValidationError

from fancontrol.engine import Engine
from fancontrol.experiments import ExperimentSpec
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


class LearnRequest(BaseModel):
    base_pct: int = Field(30, ge=20, le=60)
    step_pct: int = Field(30, ge=10, le=50)
    min_settle_s: float = Field(240, ge=30, le=1800)
    max_settle_s: float = Field(600, ge=30, le=1800)


def _readable(e: ValidationError) -> str:
    """'safety: require back_at < auto_at < emergency_at' instead of pydantic's dump."""
    parts = []
    for err in e.errors():
        msg = str(err.get("msg", "")).removeprefix("Value error, ")
        loc = ".".join(str(x) for x in err.get("loc", ()))
        parts.append(f"{loc}: {msg}" if loc else msg)
    return "; ".join(parts)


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
    async def scatter(x: str, y: str, c: str | None = None, extra: str | None = None,
                      from_ts: float | None = None, to_ts: float | None = None) -> dict:
        """Rows of [x, y, c?, *extra] joined on tick timestamp."""
        keys = _check_keys(",".join(k for k in (x, y, c, extra) if k))
        if len(keys) > 6:
            raise HTTPException(400, "at most 6 keys")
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
        except ValidationError as e:
            raise HTTPException(422, _readable(e)) from None
        except ValueError as e:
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

    # ------------------------------------------------------------- learning
    @api.get("/learn/status")
    async def learn_status() -> dict:
        eng = get_engine()
        return {"active": eng.effective_mode == "learn", **eng.learn.status_payload(),
                "estimate_s": eng.learn.params.estimate_s(eng.hw.fan_count)}

    @api.post("/learn/start")
    async def learn_start(body: LearnRequest) -> dict:
        eng = get_engine()
        if eng.effective_mode == "learn" and eng.learn.state in ("running", "analyzing"):
            raise HTTPException(409, "learning already in progress")
        if body.base_pct + body.step_pct > 100 or body.min_settle_s > body.max_settle_s:
            raise HTTPException(400, "base_pct+step_pct must be <= 100 and min_settle_s <= max_settle_s")
        try:
            mode = await eng.set_mode("learn", body.model_dump())
        except ValueError as e:
            raise HTTPException(400, str(e)) from None
        if mode != "learn":
            raise HTTPException(409, eng.status_dict()["note"] or "learn unavailable")
        return {"ok": True}

    @api.post("/learn/cancel")
    async def learn_cancel() -> dict:
        eng = get_engine()
        if eng.effective_mode != "learn":
            raise HTTPException(409, "not learning")
        await eng.set_mode("curve")
        return {"ok": True}

    # --------------------------------------------------------------- models
    @api.get("/model")
    async def active_model() -> dict:
        row = await get_engine().storage.get_model()
        return {"model": row}

    @api.get("/models")
    async def models() -> dict:
        return {"models": await get_engine().storage.list_models()}

    @api.get("/models/{model_id}")
    async def model_by_id(model_id: int) -> dict:
        row = await get_engine().storage.get_model(model_id)
        if row is None:
            raise HTTPException(404, "no such model")
        return row

    @api.get("/contrib")
    async def contrib() -> dict:
        """Fan contribution model, probing status and noise/temperature trade-off."""
        return get_engine().contrib_payload()

    @api.post("/contrib/refit")
    async def contrib_refit() -> dict:
        model = await get_engine().refit_contrib()
        if model is None:
            raise HTTPException(409, "not enough history yet (needs about 25 minutes)")
        return get_engine().contrib_payload()

    @api.post("/models/{model_id}/activate")
    async def activate(model_id: int) -> dict:
        try:
            await get_engine().activate_model(model_id)
        except ValueError as e:
            raise HTTPException(404 if "no such" in str(e) else 400, str(e)) from None
        return {"ok": True}

    # ---------------------------------------------------------- experiments
    @api.get("/experiments")
    async def experiments() -> dict:
        eng = get_engine()
        return {"experiments": await eng.storage.list_experiments(),
                "running": eng.experiments.status_payload()}

    @api.post("/experiments")
    async def start_experiment(body: ExperimentSpec) -> dict:
        eng = get_engine()
        if body.sim_load_pct is not None and not eng.hw.is_mock:
            raise HTTPException(400, "sim_load_pct only available with mock backend")
        if eng.effective_mode in ("emergency", "learn"):
            raise HTTPException(409, f"cannot start an experiment during {eng.effective_mode}")
        try:
            exp_id = await eng.experiments.start(body)
        except ValueError as e:
            raise HTTPException(409, str(e)) from None
        return {"ok": True, "id": exp_id}

    @api.get("/experiments/{exp_id}")
    async def experiment(exp_id: int) -> dict:
        row = await get_engine().storage.get_experiment(exp_id)
        if row is None:
            raise HTTPException(404, "no such experiment")
        return row

    @api.post("/experiments/{exp_id}/cancel")
    async def cancel_experiment(exp_id: int) -> dict:
        eng = get_engine()
        if not eng.experiments.running or eng.experiments.exp_id != exp_id:
            raise HTTPException(409, "that experiment is not running")
        eng.experiments.cancel("cancelled by operator", restore=True)
        return {"ok": True}
