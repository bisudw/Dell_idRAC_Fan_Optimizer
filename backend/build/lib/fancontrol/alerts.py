"""Optional webhook alerts with rate limiting."""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

import httpx

logger = logging.getLogger(__name__)


class AlertDispatcher:
    """POST JSON alerts to a configured webhook (Discord/ntfy compatible)."""

    def __init__(self, webhook_url: str, min_interval_s: float = 60.0) -> None:
        self._url = webhook_url.strip()
        self._min_interval = min_interval_s
        self._last_sent: dict[str, float] = {}

    @property
    def enabled(self) -> bool:
        return bool(self._url)

    async def send(self, kind: str, message: str, data: dict[str, Any] | None = None) -> None:
        if not self.enabled:
            return
        now = time.time()
        last = self._last_sent.get(kind, 0)
        if now - last < self._min_interval:
            return
        self._last_sent[kind] = now
        body = {"kind": kind, "message": message, "data": data or {}}
        try:
            async with httpx.AsyncClient(timeout=8.0) as client:
                await client.post(self._url, json=body)
        except Exception:
            logger.exception("webhook alert failed")