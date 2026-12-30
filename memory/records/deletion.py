"""Deleting, in every index (memory pack R11, changes 15 and 34).

- A memory: hidden at once, and its vector and quoted words are gone. The chat message it came from is not
  touched, neither in the chat nor in the search over old chats (Ahsan, 2026-12-30; the architecture says
  "every copy", so the lead should confirm).
- Chat messages or files: their rows leave the index, and summaries that covered them go too. The caller
  makes those again without the deleted turns, with ``memory.history.summary``.
- An account: every index row of its owner.

The text of a revoked memory stays in its row and in its candidate until the backend erases it
(roadmap S7.4).
"""

from __future__ import annotations

from collections.abc import Collection, Iterable
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import UUID

from memory.access.context import AuthContext
from memory.access.filters import Where, equals, one_of
from memory.database import Database
from memory.records.queries import MemoryWriter, memory_id_of, require_deletable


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
        db.execute(
            "UPDATE um_source_evidence SET quote = '', retention_state = 'deleted' WHERE memory_id = %(memory_id)s", wanted
        )


def forget_messages(db: Database, chat_kind: str, chat_id: int, message_ids: Iterable[Any]) -> tuple[LostSummary, ...]:
    """After chat messages were deleted. The caller has checked that they were the user's to delete."""
    if chat_kind not in ("brain", "room"):
        raise ValueError("unknown chat kind")
    with db.atomic():
        message_ids = list(message_ids)
        lost = _forget(db, equals("chat_kind", chat_kind), chat_id, message_ids)
        for number in _numbers(message_ids) if chat_kind == "brain" else ():
            db.execute(
                "UPDATE um_source_evidence SET quote = '', retention_state = 'deleted' "
                "WHERE provider = 'flobrain' AND conversation_id = %(chat_id)s AND message_id = %(message_id)s",
                {"chat_id": str(chat_id), "message_id": str(number)},
            )
        return tuple(lost)


def forget_chat(db: Database, chat_kind: str, chat_id: int) -> None:
    """After a whole chat was deleted. The caller has checked that it was the user's to delete."""
    if chat_kind not in ("brain", "room"):
        raise ValueError("unknown chat kind")
    where = equals("chat_kind", chat_kind) & equals("chat_id", chat_id)
    with db.atomic():
        db.execute(f"DELETE FROM rt_history_chunks WHERE {where.sql}", where.params)
        if chat_kind == "brain":
            db.execute(
                "UPDATE um_source_evidence SET quote = '', retention_state = 'deleted' "
                "WHERE provider = 'flobrain' AND conversation_id = %(chat_id)s",
                {"chat_id": str(chat_id)},
            )


def forget_documents(db: Database, document_ids: Collection[Any]) -> int:
    """After files were deleted. The caller has checked that they were the user's to delete."""
    where = one_of("document_id", document_ids)
    return db.execute(f"DELETE FROM rt_document_chunks WHERE {where.sql}", where.params)


def forget_account(db: Database, user_id: UUID, space_id: UUID | None) -> None:
    """Before the account row is deleted. Team memories belong to the team and stay.

    Knowledge files have no personal owner, so there is nothing of the user in that index.
    """
    owner = equals("owner_id", str(user_id))
    with db.atomic():
        db.execute(f"DELETE FROM rt_history_chunks WHERE {owner.sql}", owner.params)
        db.execute(f"DELETE FROM rt_document_chunks WHERE {owner.sql}", owner.params)
        if space_id is not None:
            space = equals("space_id", str(space_id))
            db.execute(f"UPDATE um_memories SET status = 'revoked', embedding = NULL WHERE {space.sql}", space.params)


def _numbers(message_ids: Iterable[Any]) -> list[int]:
    """FloBrain's chat messages have whole numbers as ids; anything else is not one of them."""
    return sorted({int(value) for value in message_ids if str(value).isascii() and str(value).isdecimal()})


def _forget(db: Database, owner: Where, chat_id: int, message_ids: Iterable[Any]) -> list[LostSummary]:
    lost = {}
    for number in _numbers(message_ids):
        # A turn has the same first and last id. A summary covers the range between them.
        where = owner & Where(
            "chat_id = %(chat_id)s AND first_message_id <= %(message_id)s AND last_message_id >= %(message_id)s",
            {"chat_id": chat_id, "message_id": number},
        )
        for row in db.query(f"SELECT id, chat_kind, first_message_id, last_message_id FROM rt_history_chunks WHERE {where.sql}", where.params):
            if row["first_message_id"] != row["last_message_id"]:
                lost[row["id"]] = LostSummary(row["chat_kind"], chat_id, row["first_message_id"], row["last_message_id"])
        db.execute(f"DELETE FROM rt_history_chunks WHERE {where.sql}", where.params)
    return list(lost.values())
