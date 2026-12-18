"""FloBrain's score table: read-only for FloRouter, with a local cached copy.

FloRouter refreshes its copy on a timer and also keeps it on disk. When the
source cannot be read it keeps routing from the last copy (NFR-5); with no copy
at all the policy lookup finds nothing and the default model is used.
"""
from __future__ import annotations

import asyncio
import csv
import io
import json
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Optional
from urllib.parse import urlsplit, urlunsplit

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

logger = logging.getLogger(__name__)

_URL_IN_TEXT = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://[^\s'\"<>]+")


def _redact_url(url: str) -> str:
    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
        port = parts.port
    except ValueError:
        return "<url>"
    if ":" in host:
        host = f"[{host}]"
    netloc = f"{host}:{port}" if port else host
    return urlunsplit((parts.scheme, netloc, parts.path, "", ""))


def redact_urls(text: str) -> str:
    """Text with every URL in it cut to scheme, host, port and path.

    User info (user:pass@), query strings and fragments can hold credentials,
    so none of them is ever stored, logged or reported.
    """
    return _URL_IN_TEXT.sub(lambda m: _redact_url(m.group(0)), text)


class ScoreRow(BaseModel):
    """One row: FloBrain's result for a task type, difficulty and model (FR-22)."""

    model_config = ConfigDict(extra="ignore", protected_namespaces=())

    task_type: str = Field(min_length=1)
    difficulty: str = Field(min_length=1)
    model: str = Field(min_length=1)  # LiteLLM model name
    model_version: str = ""
    pass_rate: float = Field(ge=0, le=1)
    n_items: int = Field(default=0, ge=0)
    cost_per_request_usd: float = Field(ge=0)
    latency_p50_ms: int = Field(default=0, ge=0)
    latency_p95_ms: int = Field(default=0, ge=0)
    grader: str = ""
    tested_at: datetime

    @field_validator("tested_at")
    @classmethod
    def _utc(cls, value: datetime) -> datetime:
        return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value


@dataclass
class ScoreTable:
    rows: list[ScoreRow] = field(default_factory=list)
    # (task_type, difficulty) -> {model: newest row}
    cells: dict[tuple[str, str], dict[str, ScoreRow]] = field(default_factory=dict)
    tasks: set[str] = field(default_factory=set)

    @classmethod
    def from_rows(cls, rows: list[ScoreRow]) -> "ScoreTable":
        table = cls(rows=list(rows))
        for row in rows:
            table.tasks.add(row.task_type)
            cell = table.cells.setdefault((row.task_type, row.difficulty), {})
            current = cell.get(row.model)
            if current is None or row.tested_at > current.tested_at:
                cell[row.model] = row
        return table

    @property
    def empty(self) -> bool:
        return not self.rows

    def cell(self, task_type: str, difficulty: str) -> dict[str, ScoreRow]:
        return self.cells.get((task_type, difficulty), {})

    def routable_models(self, staleness_days: float, now: Optional[datetime] = None) -> set[str]:
        """Models with at least one score newer than the staleness limit (FR-5)."""
        now = now or datetime.now(timezone.utc)
        limit = timedelta(days=staleness_days)
        return {row.model for row in self.rows if now - row.tested_at <= limit}


class ScoreTableError(Exception):
    pass


def parse_rows(text: str, *, is_csv: bool) -> list[ScoreRow]:
    """Parse a JSON list (or {"rows": [...]}) or a CSV into rows. Bad rows are skipped."""
    if is_csv:
        raw_rows = list(csv.DictReader(io.StringIO(text)))
    else:
        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            raise ScoreTableError(f"score table is not valid JSON: {exc}") from exc
        raw_rows = data.get("rows") if isinstance(data, dict) else data
        if not isinstance(raw_rows, list):
            raise ScoreTableError('score table must be a list of rows or {"rows": [...]}')
    rows: list[ScoreRow] = []
    skipped = 0
    for raw in raw_rows:
        try:
            rows.append(ScoreRow.model_validate(raw))
        except ValidationError:
            skipped += 1
    if skipped:
        logger.warning("score table: skipped %d invalid row(s)", skipped)
    if not rows:
        raise ScoreTableError("score table has no valid rows")
    return rows


class ScoreTableStore:
    """Keeps FloRouter's copy of the score table fresh."""

    def __init__(
        self,
        source_getter: Callable[[], str],
        cache_path: Path,
        client: httpx.AsyncClient,
        on_error: Optional[Callable[[str], None]] = None,
    ) -> None:
        self._source_getter = source_getter
        self.cache_path = Path(cache_path)
        self._client = client
        self._on_error = on_error
        self.table = ScoreTable()
        self.origin = "none"  # "source", "cache" or "none"
        self.source_ok = False
        self.last_ok_at: Optional[datetime] = None
        self.last_error: Optional[str] = None

    async def start(self) -> None:
        if not await self.refresh():
            self._load_cache()

    async def _read_source(self) -> list[ScoreRow]:
        source = self._source_getter()
        if source.startswith(("http://", "https://")):
            response = await self._client.get(source, timeout=10.0)
            response.raise_for_status()
            is_csv = "csv" in response.headers.get("content-type", "") or source.lower().endswith(".csv")
            return parse_rows(response.text, is_csv=is_csv)
        text = await asyncio.to_thread(Path(source).read_text, "utf-8")
        return parse_rows(text, is_csv=source.lower().endswith(".csv"))

    async def refresh(self) -> bool:
        """Re-read the source. On failure the current copy stays in force."""
        try:
            rows = await self._read_source()
        except Exception as exc:  # noqa: BLE001 - any read failure keeps the cached copy
            self.source_ok = False
            self.last_error = redact_urls(f"{type(exc).__name__}: {exc}")
            logger.warning("score table refresh failed, keeping the cached copy: %s", self.last_error)
            if self._on_error:
                self._on_error(self.last_error)
            return False
        self.table = ScoreTable.from_rows(rows)
        self.origin = "source"
        self.source_ok = True
        self.last_ok_at = datetime.now(timezone.utc)
        self.last_error = None
        await asyncio.to_thread(self._write_cache, rows)
        return True

    def _write_cache(self, rows: list[ScoreRow]) -> None:
        try:
            self.cache_path.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "cached_at": datetime.now(timezone.utc).isoformat(),
                "rows": [row.model_dump(mode="json") for row in rows],
            }
            tmp = self.cache_path.with_suffix(self.cache_path.suffix + ".tmp")
            tmp.write_text(json.dumps(payload), encoding="utf-8")
            tmp.replace(self.cache_path)
        except OSError as exc:
            logger.warning("could not write the score table cache: %s", exc)

    def _load_cache(self) -> bool:
        try:
            rows = parse_rows(self.cache_path.read_text(encoding="utf-8"), is_csv=False)
        except (OSError, ScoreTableError) as exc:
            logger.warning("no usable score table cache (%s): routing will use the default model", exc)
            return False
        self.table = ScoreTable.from_rows(rows)
        self.origin = "cache"
        logger.warning("score table loaded from the cached copy (%d rows)", len(rows))
        return True

    def status(self) -> dict:
        return {
            "origin": self.origin,
            "source_ok": self.source_ok,
            "rows": len(self.table.rows),
            "last_ok_at": self.last_ok_at.isoformat() if self.last_ok_at else None,
            "last_error": self.last_error,
        }
