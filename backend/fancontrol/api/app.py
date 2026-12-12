"""FastAPI application factory."""

from __future__ import annotations

import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import APIRouter, FastAPI
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from fancontrol import __version__
from fancontrol.api.metrics import render_prometheus

from fancontrol.api.routes import attach_routes
from fancontrol.api.ws import attach_ws
from fancontrol.collector import Collector
from fancontrol.config import AppConfig, load_config
from fancontrol.engine import Engine
from fancontrol.hardware.ipmi import IpmiBackend
from fancontrol.hardware.mock import MockBackend
from fancontrol.storage import Storage

logger = logging.getLogger(__name__)


def create_backend(config: AppConfig) -> tuple[Engine, Storage, Collector, MockBackend | IpmiBackend]:
    if config.hardware.backend == "mock":
        hw = MockBackend(config.hardware)
    else:
        hw = IpmiBackend(config.hardware)
    storage = Storage(config.storage.path, flush_s=config.storage.flush_s,
                      raw_keep_days=config.storage.raw_keep_days)
    collector = Collector(hw, config.intervals)
    engine = Engine(config, hw, storage, collector)
    return engine, storage, collector, hw


def _find_dist() -> Path | None:
    """Locate the built dashboard: $FANCONTROL_WEB, then <repo>/frontend/dist."""
    env = os.environ.get("FANCONTROL_WEB")
    candidates = [Path(env)] if env else []
    candidates.append(Path(__file__).resolve().parents[3] / "frontend" / "dist")
    for c in candidates:
        if (c / "index.html").is_file():
            return c.resolve()
    return None


def create_app(
    config_path: str | None = None,
    config: AppConfig | None = None,
    prebuilt_engine: Engine | None = None,
) -> FastAPI:
    cfg = config or load_config(config_path or "config.example.toml")
    engine_holder: dict[str, Engine] = {}

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if prebuilt_engine is not None:
            eng = prebuilt_engine
        else:
            eng, _, _, _ = create_backend(cfg)
        engine_holder["engine"] = eng
        await eng.start()
        yield
        await eng.stop()

    app = FastAPI(title="FanControl", version=__version__, lifespan=lifespan)

    def get_engine() -> Engine:
        return engine_holder["engine"]

    api_router = APIRouter(prefix="/api")
    attach_routes(api_router, get_engine)
    app.include_router(api_router)
    ws_router = APIRouter()
    attach_ws(ws_router, get_engine)
    app.include_router(ws_router)

    @app.get("/metrics")
    async def metrics():
        from fastapi.responses import PlainTextResponse

        return PlainTextResponse(render_prometheus(get_engine()))

    dist = _find_dist()
    if dist is not None:
        if (dist / "assets").is_dir():
            app.mount("/assets", StaticFiles(directory=dist / "assets"), name="assets")

        @app.get("/{full_path:path}")
        async def spa(full_path: str):
            if full_path.startswith(("api/", "ws")):
                return JSONResponse({"detail": "Not Found"}, status_code=404)
            target = (dist / full_path).resolve()
            # Only serve files inside dist; anything else gets the SPA shell.
            if full_path and target.is_file() and target.is_relative_to(dist):
                return FileResponse(target)
            return FileResponse(dist / "index.html")
    else:

        @app.get("/")
        async def root():
            return JSONResponse(
                {
                    "service": "fancontrol",
                    "version": __version__,
                    "hint": "Build frontend to frontend/dist for SPA",
                }
            )

    return app