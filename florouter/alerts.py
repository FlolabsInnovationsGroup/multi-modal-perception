"""Alerts: decision-log write failures and a rise in fallbacks (NFR-12).

An alert is a CRITICAL log line with a stable `alert=<kind>` marker, plus an
optional webhook POST. Repeats of one kind are held back for a while so a
sustained fault does not flood the channel.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from collections import Counter, deque
from typing import Any, Optional

import httpx

from .config import AlertsCfg

logger = logging.getLogger("florouter.alerts")


class Alerts:
    def __init__(self, client: Optional[httpx.AsyncClient] = None, webhook_url: Optional[str] = None) -> None:
        self._client = client
        self._webhook_url = webhook_url
        self.counts: Counter[str] = Counter()
        self.recent: deque[dict[str, Any]] = deque(maxlen=200)
        self._last_sent: dict[str, float] = {}
        self._fallbacks: deque[bool] = deque()
        self._tasks: set[asyncio.Task] = set()

    def fire(self, kind: str, message: str, repeat_after_seconds: float = 0.0, **fields: Any) -> bool:
        """Raise an alert. Returns False when a repeat was held back."""
        self.counts[kind] += 1
        now = time.monotonic()
        last = self._last_sent.get(kind)
        if last is not None and repeat_after_seconds > 0 and now - last < repeat_after_seconds:
            return False
        self._last_sent[kind] = now
        event = {"alert": kind, "message": message, **fields}
        self.recent.append(event)
        logger.critical("alert=%s %s %s", kind, message, json.dumps(fields, default=str))
        if self._webhook_url and self._client is not None:
            try:
                task = asyncio.get_running_loop().create_task(self._post(event))
                self._tasks.add(task)
                task.add_done_callback(self._tasks.discard)
            except RuntimeError:
                pass  # no running loop (startup or tests): the log line is the alert
        return True

    async def _post(self, event: dict[str, Any]) -> None:
        try:
            text = f"FloRouter alert: {event['alert']}: {event['message']}"
            await self._client.post(self._webhook_url, json={"text": text, **event}, timeout=5.0)
        except Exception as exc:  # noqa: BLE001 - an alert must never break a request
            logger.error("alert webhook failed: %s", exc)

    def observe_fallback(self, used: bool, cfg: AlertsCfg) -> None:
        """Track whether LiteLLM had to fall back, and alert when the rate climbs."""
        self._fallbacks.append(used)
        while len(self._fallbacks) > cfg.fallback_window:
            self._fallbacks.popleft()
        total = len(self._fallbacks)
        if total < cfg.fallback_min_requests:
            return
        rate = sum(self._fallbacks) / total
        if rate > cfg.fallback_rate_threshold:
            self.fire(
                "fallback_rate_high",
                f"{rate:.0%} of the last {total} routed requests needed a fallback",
                repeat_after_seconds=cfg.repeat_after_seconds,
                rate=round(rate, 4),
                window=total,
            )
