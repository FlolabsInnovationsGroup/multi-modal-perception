"""Shadow-eval sampling: keep the prompt for a sample of live requests.

Prompt text is stored only here, only for sampled requests, never for private
requests, and is deleted after the retention period (SRS "Data"; NFR-8). FloBrain
reads this file to re-answer each sample with a stronger model and grade both
(FR-26); that grading run is FloBrain's, not FloRouter's.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import random
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

from .config import ShadowCfg

logger = logging.getLogger(__name__)


class ShadowSampler:
    def __init__(self, path: Path, rng: Optional[random.Random] = None) -> None:
        self.path = Path(path)
        self._rng = rng or random.Random()
        self._lock = threading.Lock()

    def should_sample(self, private: bool, cfg: ShadowCfg) -> bool:
        if private or cfg.sample_rate <= 0:
            return False
        return self._rng.random() < cfg.sample_rate

    def _append(self, line: str) -> None:
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with open(self.path, "a", encoding="utf-8") as handle:
                handle.write(line + "\n")

    async def store(self, record: dict[str, Any], messages: list, response_text: Optional[str]) -> None:
        """Store one sample. `record` is the request's decision record."""
        if record.get("private"):
            return  # second guard: private text is never written
        sample = {
            "request_id": record.get("request_id"),
            "ts": record.get("ts"),
            "app": record.get("app"),
            "task_type": record.get("task_type"),
            "difficulty": record.get("difficulty"),
            "chosen_model": record.get("chosen_model"),
            "served_model": record.get("served_model"),
            "messages": messages,
            "response_text": response_text,
        }
        try:
            await asyncio.to_thread(self._append, json.dumps(sample, default=str))
        except Exception as exc:  # noqa: BLE001 - sampling must never break a request
            logger.error("could not store a shadow sample: %s", exc)

    def purge(self, retention_days: float, now: Optional[datetime] = None) -> int:
        """Delete samples older than the retention period. Returns how many were removed."""
        now = now or datetime.now(timezone.utc)
        cutoff = now - timedelta(days=retention_days)
        with self._lock:
            if not self.path.exists():
                return 0
            kept: list[str] = []
            removed = 0
            with open(self.path, "r", encoding="utf-8") as handle:
                for line in handle:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        ts = datetime.fromisoformat(json.loads(line)["ts"])
                    except (ValueError, KeyError, TypeError):
                        removed += 1  # unreadable rows are dropped, not kept forever
                        continue
                    if ts < cutoff:
                        removed += 1
                    else:
                        kept.append(line)
            if removed:
                tmp = self.path.with_suffix(self.path.suffix + ".tmp")
                tmp.write_text("".join(line + "\n" for line in kept), encoding="utf-8")
                os.replace(tmp, self.path)
            return removed
