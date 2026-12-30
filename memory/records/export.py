"""The export document of one memory space (03-CONTRACTS 2.5)."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timezone
from typing import Any

from memory.access.context import EXPORT, AuthContext, require_scope
from memory.database import Database
from memory.records.queries import EVIDENCE_COLUMNS, MemoryFilter, conditions, read_memories
from memory.settings import MemorySettings

EXPORT_VERSION = "1.0"
_LEFT_OUT = {"space_id", "evidence_count", "expires_at"}
_EVIDENCE_BATCH = 500


class ExportTooLarge(Exception):
    """More memories than one export may hold. Nothing is cut off silently."""


RecordEvent = Callable[[AuthContext, str, Mapping[str, Any]], None]  # (ctx, event type, payload without text)


def _plain(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.isoformat()
    return value if isinstance(value, (str, int, float, bool, list, dict)) or value is None else str(value)


def content_hash(memories: Sequence[Mapping[str, Any]]) -> str:
    """Lets a reader check that the file was not changed. The same memories give the same hash."""
    text = json.dumps(memories, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()


def build_export(
    ctx: AuthContext, db: Database, record_event: RecordEvent, *, statuses: Sequence[str] | None = None,
    kinds: Sequence[str] | None = None, include_evidence: bool = True, now: datetime | None = None,
    settings: MemorySettings | None = None,
) -> dict[str, Any]:
    """Everything the user sees in this space, as one JSON document. Quoted words are not in it."""
    require_scope(ctx, EXPORT)
    settings = settings or MemorySettings.from_env()
    now = now or datetime.now(timezone.utc)
    statuses = sorted(set(statuses or ("active",)))
    where = conditions(ctx, MemoryFilter(kinds=tuple(kinds or ()), statuses=tuple(statuses)), now)
    with db.atomic():  # the event is written with the export, or neither
        rows = read_memories(db, where, limit=settings.export_max_memories + 1)
        if len(rows) > settings.export_max_memories:
            raise ExportTooLarge("Too many memories for one export.")
        evidence = _evidence(db, [str(row["id"]) for row in rows])
        memories = []
        for row in rows:
            memory = {name: _plain(value) for name, value in row.items() if name not in _LEFT_OUT}
            sources = evidence.get(memory["id"], [])
            if include_evidence:
                memory["evidence"] = [{name: _plain(item[name]) for name in EVIDENCE_COLUMNS} for item in sources]
            origins = {(item["provider"], _plain(item["import_job_id"]), item["method"]) for item in sources}
            memory["source_attribution"] = [
                {"provider": provider, "import_job_id": job, "method": method}
                for provider, job, method in sorted(origins, key=str)
            ]
            memories.append(memory)
        filters = {"status": statuses, "kind": sorted(set(kinds)) if kinds else None}
        record_event(ctx, "memory.exported", {"count": len(memories), "filters": filters})
    scope = {"type": ctx.space_kind, "space_id": str(ctx.space_id)}
    if ctx.org_id is not None:
        scope["org_id"] = ctx.org_id
    return {
        "export_version": EXPORT_VERSION,
        "exported_at": now.isoformat(),
        "exported_by": str(ctx.user_id),
        "scope": scope,
        "filters": filters,
        "memories": memories,
        "manifest": {"count": len(memories), "content_sha256": content_hash(memories)},
    }


def _evidence(db: Database, memory_ids: list[str]) -> dict[str, list[Mapping[str, Any]]]:
    columns = ", ".join(f"e.{name}" for name in EVIDENCE_COLUMNS)
    found: dict[str, list[Mapping[str, Any]]] = {}
    for start in range(0, len(memory_ids), _EVIDENCE_BATCH):
        ids = {f"id_{n}": value for n, value in enumerate(memory_ids[start : start + _EVIDENCE_BATCH])}
        rows = db.query(
            f"SELECT e.memory_id, e.import_job_id, j.method, {columns} FROM um_source_evidence e "
            "LEFT JOIN um_import_jobs j ON j.id = e.import_job_id "
            f"WHERE e.memory_id IN ({', '.join(f'%({name})s' for name in ids)}) ORDER BY e.id",
            ids,
        )
        for row in rows:
            found.setdefault(str(row["memory_id"]), []).append(row)
    return found
