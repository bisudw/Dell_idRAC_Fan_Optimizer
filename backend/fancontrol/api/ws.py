"""WebSocket live stream: tick every 1s + events."""

from __future__ import annotations

import asyncio
import logging

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from fancontrol.engine import Engine

logger = logging.getLogger(__name__)

router = APIRouter()


async def _ws_loop(ws: WebSocket, engine: Engine) -> None:
    await ws.accept()
    event_q = engine.subscribe_events()
    try:
        while True:
            if engine.broadcast.payload:
                await ws.send_json({"type": "tick", **engine.broadcast.payload})
            try:
                evt = await asyncio.wait_for(event_q.get(), timeout=1.0)
                await ws.send_json(evt)
            except TimeoutError:
                if engine.broadcast.payload:
                    await ws.send_json({"type": "tick", **engine.broadcast.payload})
    except WebSocketDisconnect:
        pass
    finally:
        if event_q in engine.broadcast.listeners:
            engine.broadcast.listeners.remove(event_q)


def attach_ws(router: APIRouter, get_engine) -> None:
    @router.websocket("/ws")
    async def websocket_endpoint(ws: WebSocket) -> None:
        engine: Engine = get_engine()
        await _ws_loop(ws, engine)