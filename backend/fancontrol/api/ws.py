"""WebSocket live stream: one `tick` per second plus `event` messages."""

from __future__ import annotations

import logging
from typing import Callable

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from fancontrol.engine import Engine

logger = logging.getLogger(__name__)


async def _ws_loop(ws: WebSocket, engine: Engine) -> None:
    await ws.accept()
    queue = engine.subscribe_events()
    try:
        # Send the current state immediately so the dashboard renders without waiting.
        if engine.broadcast.payload:
            await ws.send_json({"type": "tick", **engine.broadcast.payload})
        while True:
            await ws.send_json(await queue.get())
    except WebSocketDisconnect:
        pass
    except Exception:
        logger.debug("websocket closed", exc_info=True)
    finally:
        engine.unsubscribe_events(queue)


def attach_ws(router: APIRouter, get_engine: Callable[[], Engine]) -> None:
    @router.websocket("/ws")
    async def websocket_endpoint(ws: WebSocket) -> None:
        await _ws_loop(ws, get_engine())
