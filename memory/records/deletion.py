"""Deleting, in every index (memory pack R11, changes 15 and 34).

- A memory: hidden at once, and its vector and quoted words are gone. The chat message it came from is not
  touched, neither in the chat nor in the search over old chats (Ahsan, 2026-12-30; the architecture says
  "every copy", so the lead should confirm).
- Chat messages, chats or files: their rows leave the index, and summaries that covered a message go too. The
  caller makes those again without the deleted turns, with ``memory.history.summary``. The quoted words leave
  the memories and the candidates. A candidate without another source can then only be rejected: nothing
  becomes a memory without its source (Ahsan, 2026-12-30).
- An account: every index row of its owner, and the words from the owner's chats in the memories of teams.

These functions need the ``rt_`` tables (memory pack R3). The text of a revoked memory stays in its row and in
its candidate until the backend erases it (roadmap S7.4).
"""

from __future__ import annotations

import json
from collections.abc import Collection, Iterable
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import UUID

from memory.access.context import AuthContext
from memory.access.filters import Where, equals, one_of, whole_numbers
from memory.database import Database
from memory.records.queries import MemoryWriter, from_json, memory_id_of, require_deletable

_NO_QUOTE = "UPDATE um_source_evidence SET quote = '', retention_state = 'deleted'"


@dataclass(frozen=True)
class LostSummary:
    """A summary that was removed because a turn it covered is gone. Make it again from the other turns."""

    chat_kind: str
    chat_id: int
    first_message_id: int
    last_message_id: int


def delete_memory(
    ctx: AuthContext, db: Database, writer: MemoryWriter, memory_id: object, *, indexed: bool = True,
    now: datetime | None = None,
) -> None:
    """All of it in one transaction. Raises ``NotFound`` for a foreign memory and for one already deleted.

    ``indexed`` is false until the memories table has its ``embedding`` column (memory pack R3).
    """
    with db.atomic():
        memory = require_deletable(ctx, db, memory_id, now)
        writer.revoke_memory(ctx, memory_id_of(memory["id"]), actor_id=ctx.user_id)
        wanted = {"memory_id": str(memory["id"])}
        if indexed:
            db.execute("UPDATE um_memories SET embedding = NULL WHERE id = %(memory_id)s", wanted)
        db.execute(f"{_NO_QUOTE} WHERE memory_id = %(memory_id)s", wanted)
        db.execute("UPDATE um_memory_candidates SET evidence = '[]' WHERE committed_memory_id = %(memory_id)s", wanted)


def forget_messages(db: Database, chat_kind: str, chat_id: int, message_ids: Iterable[Any]) -> tuple[LostSummary, ...]:
    """After chat messages were deleted. The caller has checked that they were the user's to delete.

    Two calls at the same moment can both return the same summary. So replace the stored summary of that range
    instead of adding a second one, and check before saving that none of its messages was deleted meanwhile.
    """
    _check_kind(chat_kind)
    numbers = whole_numbers(message_ids)
    lost: dict[Any, LostSummary] = {}
    with db.atomic():
        for number in numbers:
            # A turn has the same first and last id. A summary covers the range between them.
            where = equals("chat_kind", chat_kind) & Where(
                "chat_id = %(chat_id)s AND first_message_id <= %(message_id)s AND last_message_id >= %(message_id)s",
                {"chat_id": chat_id, "message_id": number},
            )
            for row in db.query(f"SELECT id, first_message_id, last_message_id FROM rt_history_chunks WHERE {where.sql}", where.params):
                if row["first_message_id"] != row["last_message_id"]:
                    lost[row["id"]] = LostSummary(chat_kind, chat_id, row["first_message_id"], row["last_message_id"])
            db.execute(f"DELETE FROM rt_history_chunks WHERE {where.sql}", where.params)
            if chat_kind == "brain":  # memories are captured from the user's own chats, never from a room
                _forget_quotes(db, chat_id, number)
    return tuple(lost.values())


def forget_chat(db: Database, chat_kind: str, chat_id: int) -> None:
    """After a whole chat was deleted. The caller has checked that it was the user's to delete."""
    _check_kind(chat_kind)
    where = equals("chat_kind", chat_kind) & equals("chat_id", chat_id)
    with db.atomic():
        db.execute(f"DELETE FROM rt_history_chunks WHERE {where.sql}", where.params)
        if chat_kind == "brain":
            _forget_quotes(db, chat_id)


def forget_documents(db: Database, document_ids: Collection[Any]) -> int:
    """After files were deleted. The caller has checked that they were the user's to delete."""
    where = one_of("document_id", document_ids)
    return db.execute(f"DELETE FROM rt_document_chunks WHERE {where.sql}", where.params)


def forget_account(db: Database, user_id: UUID, space_id: UUID | None, chat_ids: Iterable[int]) -> None:
    """Before the account row is deleted. ``space_id`` is the personal memory space, ``chat_ids`` the user's own chats.

    Team memories belong to the team and stay, without the words quoted from the user's chats. Knowledge files
    have no personal owner, so there is nothing of the user in that index. Memories are hidden here without an
    event for each: their rows and events go with the account.
    """
    owner = equals("owner_id", str(user_id))
    with db.atomic():
        for chat_id in whole_numbers(chat_ids):
            _forget_quotes(db, chat_id)
        db.execute(f"DELETE FROM rt_history_chunks WHERE {owner.sql}", owner.params)
        db.execute(f"DELETE FROM rt_document_chunks WHERE {owner.sql}", owner.params)
        if space_id is not None:
            space = equals("space_id", str(space_id))
            db.execute(f"{_NO_QUOTE} WHERE memory_id IN (SELECT id FROM um_memories WHERE {space.sql})", space.params)
            db.execute(f"UPDATE um_memories SET status = 'revoked', embedding = NULL WHERE {space.sql}", space.params)


def _check_kind(chat_kind: str) -> None:
    if chat_kind not in ("brain", "room"):
        raise ValueError("unknown chat kind")


def _forget_quotes(db: Database, chat_id: int, message_id: int | None = None) -> None:
    """Remove what memories and candidates quote from a chat, or from one of its messages."""
    source = {"provider": "flobrain", "conversation_id": str(chat_id)}
    if message_id is not None:
        source["message_id"] = str(message_id)
    where = " AND ".join(f"{name} = %({name})s" for name in source)
    db.execute(f"{_NO_QUOTE} WHERE {where}", source)
    candidates = db.query(
        "SELECT id, evidence FROM um_memory_candidates WHERE evidence @> %(source)s::jsonb", {"source": json.dumps([source])}
    )
    for candidate in candidates:
        kept = [item for item in from_json(candidate["evidence"]) if not source.items() <= item.items()]
        db.execute(
            "UPDATE um_memory_candidates SET evidence = %(kept)s::jsonb WHERE id = %(id)s",
            {"kept": json.dumps(kept), "id": str(candidate["id"])},
        )
