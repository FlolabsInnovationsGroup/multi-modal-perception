"""Pinned conversations: a conversation stays on the model of its first routed turn (FR-20).

Pins are held in memory, per FloRouter process. They expire after a TTL and the
oldest are dropped past a size limit. Running more than one FloRouter instance
needs a shared store behind this same interface.
"""
from __future__ import annotations

import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import Optional


@dataclass(frozen=True)
class Pin:
    model: str
    runner_up: Optional[str]
    task_type: Optional[str]
    difficulty: Optional[str]
    pinned_at: float


class PinStore:
    def __init__(self) -> None:
        self._pins: OrderedDict[tuple[str, str], Pin] = OrderedDict()

    def get(self, app: Optional[str], conversation_id: str, ttl_hours: float) -> Optional[Pin]:
        key = (app or "", conversation_id)
        pin = self._pins.get(key)
        if pin is None:
            return None
        if time.time() - pin.pinned_at > ttl_hours * 3600:
            del self._pins[key]
            return None
        self._pins.move_to_end(key)
        return pin

    def set(
        self,
        app: Optional[str],
        conversation_id: str,
        model: str,
        runner_up: Optional[str],
        task_type: Optional[str],
        difficulty: Optional[str],
        max_conversations: int,
    ) -> None:
        key = (app or "", conversation_id)
        self._pins[key] = Pin(model, runner_up, task_type, difficulty, time.time())
        self._pins.move_to_end(key)
        while len(self._pins) > max_conversations:
            self._pins.popitem(last=False)

    def __len__(self) -> int:
        return len(self._pins)
