"""List, open, search and change memories inside one memory space (03-CONTRACTS 2.3 and 2.4).

Reading is SQL here. Memories are created, edited and revoked through ``MemoryWriter``, the one write service
of the backend (seat M1): it locks the row, checks the version and writes the event. Only the vector, the
stored quotes and the clean-up of a deleted account are written directly by seat M2's code.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Protocol
from uuid import UUID

from memory.access.context import APPROVE, DELETE, PROPOSE, READ, SEARCH, UPDATE, AuthContext, NotFound, require_scope
from memory.access.filters import VISIBLE_STATUSES, Where, equals, one_of, own_records, own_space
from memory.database import Database
from memory.extraction.schema import KINDS, MAX_LANGUAGE_LENGTH, MAX_TAG_LENGTH, MAX_TAGS, TEXT_LIMITS
from memory.extraction.spaces import MAX_NAME_LENGTH
from memory.imports.files import is_storable
from memory.settings import MemorySettings

COLUMNS = (
    "id", "space_id", "kind", "subject", "predicate", "value", "language", "status", "sensitivity", "data_class",
    "category", "verification_status", "confidence", "valid_from", "valid_until", "observed_at", "version", "tags",
    "expires_at", "created_at", "updated_at",
)
EVIDENCE_COLUMNS = (
    "id", "provider", "source_record_id", "conversation_id", "message_id", "span_start", "span_end",
    "source_timestamp", "retention_state",
)
MAX_QUERY_LENGTH, MAX_PAGE = 200, 1_000_000


class InvalidRequest(ValueError):
    """A filter or a change that is not allowed. The message names our field, never the value."""


class MemoryWriter(Protocol):
    """``MemoryDomainService`` of the memory pack (04-INTERFACES 2). Its errors pass through unchanged."""

    def create_manual(self, ctx: AuthContext, claim: Mapping[str, Any], *, tags: list[str], actor_id: UUID) -> UUID: ...

    def update_memory(
        self, ctx: AuthContext, memory_id: UUID, *, changes: Mapping[str, Any], expected_version: int, actor_id: UUID
    ) -> Any: ...

    def revoke_memory(self, ctx: AuthContext, memory_id: UUID, *, actor_id: UUID) -> None: ...


@dataclass(frozen=True)
class MemoryFilter:
    kinds: tuple[str, ...] = ()
    statuses: tuple[str, ...] = ("active",)
    spaces: tuple[str, ...] = ()  # areas of life
    tags: tuple[str, ...] = ()  # a memory must have all of them
    text: str = ""


@dataclass(frozen=True)
class Page:
    items: tuple[dict[str, Any], ...]
    total: int
    page: int
    page_size: int


def memory_id_of(value: object) -> UUID:
    """An id that cannot exist answers like one that does not."""
    try:
        return value if isinstance(value, UUID) else UUID(str(value))
    except ValueError:
        raise NotFound("Not found.") from None


def _is_text(value: object, limit: int, *, blank: bool = False) -> bool:
    return isinstance(value, str) and len(value) <= limit and (blank or bool(value.strip())) and is_storable(value)


def conditions(ctx: AuthContext, wanted: MemoryFilter, now: datetime) -> Where:
    """The caller's own memories that match. A revoked or expired memory never does."""
    if not set(wanted.kinds) <= set(KINDS):
        raise InvalidRequest("kind")
    if not wanted.statuses or not set(wanted.statuses) <= set(VISIBLE_STATUSES):
        raise InvalidRequest("status")
    if wanted.text and not _is_text(wanted.text, MAX_QUERY_LENGTH, blank=True):
        raise InvalidRequest("text")
    if not all(_is_text(tag, MAX_TAG_LENGTH) for tag in wanted.tags):
        raise InvalidRequest("tags")
    if not all(_is_text(space, MAX_NAME_LENGTH) for space in wanted.spaces):
        raise InvalidRequest("space")
    where = own_records(ctx) & Where("(expires_at IS NULL OR expires_at > %(now)s)", {"now": now})
    where &= _named("wanted_status", "status", wanted.statuses)
    if wanted.kinds:
        where &= one_of("kind", wanted.kinds)
    if wanted.spaces:
        where &= one_of("category", wanted.spaces)
    if wanted.tags:
        where &= Where("tags @> %(tags)s::jsonb", {"tags": json.dumps(list(wanted.tags))})
    if wanted.text.strip():
        # % and _ are ordinary signs in what a user types.
        pattern = wanted.text.strip().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        match = "lower({}) LIKE lower(%(pattern)s) ESCAPE '\\'"
        fields = " OR ".join(match.format(column) for column in ("subject", "predicate", "value"))
        tags = f"EXISTS (SELECT 1 FROM jsonb_array_elements_text(tags) AS tag WHERE {match.format('tag')})"
        where &= Where(f"({fields} OR {tags})", {"pattern": f"%{pattern}%"})
    return where


def _named(prefix: str, column: str, values: Sequence[str]) -> Where:
    """``one_of`` for a column that already has a condition."""
    params = {f"{prefix}_{n}": value for n, value in enumerate(sorted(set(values)))}
    return Where(f"{column} IN ({', '.join(f'%({name})s' for name in params)})", params)


def read_memories(db: Database, where: Where, *, limit: int, offset: int = 0) -> list[dict[str, Any]]:
    evidence = "(SELECT count(*) FROM um_source_evidence e WHERE e.memory_id = um_memories.id) AS evidence_count"
    rows = db.query(
        f"SELECT {', '.join(COLUMNS)}, {evidence} FROM um_memories WHERE {where.sql} "
        "ORDER BY created_at DESC, id LIMIT %(limit)s OFFSET %(offset)s",
        {**where.params, "limit": limit, "offset": offset},
    )
    return [{**row, "tags": from_json(row["tags"])} for row in rows]


def from_json(value: Any) -> Any:
    """A JSON column comes ready to use or, from a raw Django cursor, as text."""
    return json.loads(value) if isinstance(value, str) else value


def list_memories(
    ctx: AuthContext, db: Database, wanted: MemoryFilter = MemoryFilter(), *, page: int = 1, page_size: int = 20,
    now: datetime | None = None, settings: MemorySettings | None = None,
) -> Page:
    """Newest first."""
    require_scope(ctx, READ)
    return _page(ctx, db, wanted, page, page_size, now, settings)


def search_memories(
    ctx: AuthContext, db: Database, text: str, wanted: MemoryFilter = MemoryFilter(), *, limit: int = 20,
    now: datetime | None = None, settings: MemorySettings | None = None,
) -> tuple[dict[str, Any], ...]:
    """The plain text search of the memory screen. ``memory.search.hybrid`` is the one for questions."""
    require_scope(ctx, SEARCH)
    if not text.strip():
        raise InvalidRequest("text")
    wanted = MemoryFilter(wanted.kinds, wanted.statuses, wanted.spaces, wanted.tags, text)
    return _page(ctx, db, wanted, 1, limit, now, settings).items


def _page(ctx, db, wanted, page, page_size, now, settings) -> Page:
    settings = settings or MemorySettings.from_env()
    if type(page) is not int or type(page_size) is not int or not 1 <= page <= MAX_PAGE or page_size < 1:
        raise InvalidRequest("page")
    page_size = min(page_size, settings.list_page_max)
    where = conditions(ctx, wanted, now or datetime.now(timezone.utc))
    total = db.query(f"SELECT count(*) AS total FROM um_memories WHERE {where.sql}", where.params)[0]["total"]
    items = read_memories(db, where, limit=page_size, offset=(page - 1) * page_size)
    return Page(tuple(items), total, page, page_size)


def get_memory(ctx: AuthContext, db: Database, memory_id: object, *, now: datetime | None = None) -> dict[str, Any]:
    """Raises ``NotFound`` for a missing, revoked, expired or foreign memory alike."""
    require_scope(ctx, READ)
    return _own(ctx, db, memory_id, now)


def _own(ctx: AuthContext, db: Database, memory_id: object, now: datetime | None) -> dict[str, Any]:
    where = conditions(ctx, MemoryFilter(statuses=VISIBLE_STATUSES), now or datetime.now(timezone.utc))
    where &= Where("id = %(memory_id)s", {"memory_id": str(memory_id_of(memory_id))})
    found = read_memories(db, where, limit=1)
    if not found:
        raise NotFound("Not found.")
    return found[0]


def get_evidence(ctx: AuthContext, db: Database, memory_id: object, *, now: datetime | None = None) -> list[dict[str, Any]]:
    """Where a memory comes from, with the quoted words while they are kept."""
    memory = get_memory(ctx, db, memory_id, now=now)
    rows = db.query(
        f"SELECT {', '.join(EVIDENCE_COLUMNS)}, quote FROM um_source_evidence WHERE memory_id = %(memory_id)s ORDER BY id",
        {"memory_id": str(memory["id"])},
    )
    return [{**row, "quote": row["quote"] if row["retention_state"] == "retained" else ""} for row in rows]


def get_history(ctx: AuthContext, db: Database, memory_id: object, *, now: datetime | None = None) -> list[dict[str, Any]]:
    """What happened to a memory, oldest first: ids and field names, never its text."""
    memory = get_memory(ctx, db, memory_id, now=now)
    where = own_space(ctx) & equals("memory_id", str(memory["id"]))
    rows = db.query(
        "SELECT id, event_type, actor_id, payload, created_at FROM um_memory_events "
        f"WHERE {where.sql} ORDER BY id",
        where.params,
    )
    return [{**row, "payload": from_json(row["payload"])} for row in rows]


def _check_tags(tags: object) -> None:
    if not isinstance(tags, list) or len(tags) > MAX_TAGS:
        raise InvalidRequest("tags")
    if not all(_is_text(tag, MAX_TAG_LENGTH) for tag in tags):
        raise InvalidRequest("tags")


def _check_time(name: str, value: object) -> None:
    if value is not None and not (isinstance(value, datetime) and value.tzinfo is not None):
        raise InvalidRequest(name)


def check_changes(changes: Mapping[str, Any], known_spaces: Sequence[str]) -> None:
    """Only what a user may edit. Owner, sensitivity, data class and status are set by the server."""
    if not changes:
        raise InvalidRequest("changes")
    for name, value in changes.items():
        if name in TEXT_LIMITS:
            if not _is_text(value, TEXT_LIMITS[name]):
                raise InvalidRequest(name)
        elif name == "kind":
            if value not in KINDS:
                raise InvalidRequest(name)
        elif name == "tags":
            _check_tags(value)
        elif name in ("valid_from", "valid_until"):
            _check_time(name, value)
        elif name == "category":  # moving to another area of life; a new area is made elsewhere, with the user's yes
            if value not in known_spaces:
                raise InvalidRequest(name)
        else:
            raise InvalidRequest("a field that cannot be changed")


def create_memory(
    ctx: AuthContext, writer: MemoryWriter, claim: Mapping[str, Any], *, tags: Sequence[str] = (),
    known_spaces: Sequence[str] = (),
) -> UUID:
    """A memory the user typed in. It is active at once, so in a team it needs the right to approve too."""
    require_scope(ctx, PROPOSE)
    require_scope(ctx, APPROVE)
    if not {"kind", *TEXT_LIMITS} <= claim.keys() or "tags" in claim:  # tags have an argument of their own
        raise InvalidRequest("claim")
    language = claim.get("language", "en")
    if not _is_text(language, MAX_LANGUAGE_LENGTH):
        raise InvalidRequest("language")
    check_changes({**{name: value for name, value in claim.items() if name != "language"}, "tags": list(tags)}, known_spaces)
    return writer.create_manual(ctx, dict(claim), tags=list(tags), actor_id=ctx.user_id)


def update_memory(
    ctx: AuthContext, db: Database, writer: MemoryWriter, memory_id: object, changes: Mapping[str, Any], *,
    expected_version: int, known_spaces: Sequence[str] = (), indexed: bool = True, now: datetime | None = None,
) -> dict[str, Any]:
    """The changed memory. The writer refuses an old ``expected_version``.

    ``indexed`` is false until the memories table has its ``embedding`` column (memory pack R3).
    """
    require_scope(ctx, UPDATE)
    if type(expected_version) is not int or expected_version < 1:
        raise InvalidRequest("expected_version")
    check_changes(changes, known_spaces)
    memory = _own(ctx, db, memory_id, now)
    with db.atomic():
        writer.update_memory(
            ctx, memory_id_of(memory["id"]), changes=dict(changes), expected_version=expected_version, actor_id=ctx.user_id
        )
        if indexed and changes.keys() & TEXT_LIMITS.keys():  # the vector belongs to the old text; the index worker makes a new one
            db.execute("UPDATE um_memories SET embedding = NULL WHERE id = %(memory_id)s", {"memory_id": str(memory["id"])})
        return _own(ctx, db, memory_id, now)


def require_deletable(ctx: AuthContext, db: Database, memory_id: object, now: datetime | None = None) -> dict[str, Any]:
    require_scope(ctx, DELETE)
    return _own(ctx, db, memory_id, now)
