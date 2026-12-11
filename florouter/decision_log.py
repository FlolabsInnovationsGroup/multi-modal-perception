"""Decision log: append-only, one record per request (FR-27).

Records are JSON lines. Prompt text is never written here. A failed write does
not fail the request: the response is returned anyway and an alert is raised.
"""
from __future__ import annotations

import asyncio
import json
import logging
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from .alerts import Alerts

logger = logging.getLogger(__name__)

# Every record carries all of these keys. The first block is the SRS field list;
# the second block is extra context that holds no prompt text.
FIELDS: tuple[str, ...] = (
    "request_id", "ts", "app", "conversation_id",
    "cause",
    "rule_hits",
    "task_type", "difficulty", "confidence", "label_source",
    "signals",
    "chosen_model", "runner_up", "served_model", "fallback_used",
    "tokens_in", "tokens_out", "cost_usd",
    "routing_ms", "total_ms",
    # extras
    "detail", "status", "stream", "private", "litellm_call_id", "config_versions",
    # How a classifier label was reached: its own difficulty and confidence,
    # p_hard from log-probabilities, a second task type, a cache hit.
    "classifier",
    # The routing mode the request ran in (policy `modes`, metadata.mode).
    "mode",
)

# The SRS lists seven causes. Two more cover cases it leaves without a name: a
# hard rule refusing the request, and an unexpected error inside routing.
CAUSES: frozenset[str] = frozenset({
    "routed", "pinned", "explicit", "bypass",
    "classifier_failed", "unknown_task", "no_passing_model",
    "rule_refused", "routing_error",
})


def new_record(request_id: str) -> dict[str, Any]:
    record: dict[str, Any] = {name: None for name in FIELDS}
    record["request_id"] = request_id
    record["ts"] = datetime.now(timezone.utc).isoformat()
    record["rule_hits"] = []
    record["signals"] = {}
    return record


class DecisionLog:
    def __init__(self, path: Path, alerts: Alerts) -> None:
        self.path = Path(path)
        self._alerts = alerts
        self._lock = threading.Lock()
        self.written = 0
        self.failed = 0

    def _append(self, line: str) -> None:
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with open(self.path, "a", encoding="utf-8") as handle:
                handle.write(line + "\n")

    async def write(self, record: dict[str, Any]) -> bool:
        """Append one record. Never raises."""
        try:
            line = json.dumps({name: record.get(name) for name in FIELDS}, default=str)
            await asyncio.to_thread(self._append, line)
        except Exception as exc:  # noqa: BLE001 - the request must still succeed
            self.failed += 1
            self._alerts.fire(
                "decision_log_write_failed",
                f"could not write the decision record: {type(exc).__name__}: {exc}",
                request_id=record.get("request_id"),
                path=str(self.path),
            )
            return False
        self.written += 1
        return True


def read_records(path: Path, since: Optional[datetime] = None) -> list[dict[str, Any]]:
    """Read the log back, for reports and tests."""
    records: list[dict[str, Any]] = []
    with open(path, "r", encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            if since is not None:
                try:
                    if datetime.fromisoformat(record["ts"]) < since:
                        continue
                except (KeyError, TypeError, ValueError):
                    continue
            records.append(record)
    return records
