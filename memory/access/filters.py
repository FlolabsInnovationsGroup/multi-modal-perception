"""The access matrix as SQL conditions (guide of 21 December, page 13).

Every read of memories, knowledge, chat history or documents puts one of these into its WHERE
clause. A cell that says "never" becomes ``FALSE``: the query runs and finds nothing.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable
from dataclasses import dataclass
from typing import Any

from memory.access.context import BUDDY, INTERNAL, MAIN_CHAT, PERSONAL_DATA, PUBLIC, ROOM_BOT, WEBSITE, AuthContext

MEMORIES, KNOWLEDGE, HISTORY, DOCUMENTS = "memories", "knowledge", "history", "documents"
VISIBLE_STATUSES = ("active", "superseded", "archived")  # revoked and deleted memories are never shown


@dataclass(frozen=True)
class Where:
    sql: str
    params: dict[str, Any]

    def __and__(self, other: "Where") -> "Where":
        if repeated := self.params.keys() & other.params.keys():
            raise ValueError(f"parameter used twice: {sorted(repeated)}")
        return Where(f"{self.sql} AND {other.sql}", self.params | other.params)


NOTHING = Where("FALSE", {})


def equals(column: str, value: Any) -> Where:
    return NOTHING if value is None else Where(f"{column} = %({column})s", {column: value})


def one_of(column: str, values: Iterable[Any]) -> Where:
    """An empty list matches nothing, never everything."""
    params = {f"{column}_{n}": value for n, value in enumerate(sorted(set(values)))}
    return Where(f"{column} IN ({', '.join(f'%({name})s' for name in params)})", params) if params else NOTHING


def at_most(column: str, value: int) -> Where:
    return Where(f"{column} <= %({column})s", {column: value})


def own_records(ctx: AuthContext) -> Where:
    """For the user's own screens: list, open, export. Not for anything that goes to an AI model.

    Contains every data class. Refuses every reader except the signed-in user.
    """
    if ctx.reader != MAIN_CHAT:
        return NOTHING
    return equals("space_id", str(ctx.space_id)) & one_of("status", VISIBLE_STATUSES)


def memories(ctx: AuthContext, spaces: Collection[str] | None = None) -> Where:
    """Memories that may answer a question. ``spaces`` narrows to areas of life; it never adds one.

    D3 is always left out: no model that may see it exists yet (ADR-017).
    """
    if ctx.reader == WEBSITE or not ctx.memory_on or ctx.space_id is None:
        return NOTHING
    where = equals("space_id", str(ctx.space_id)) & equals("status", "active")
    where &= at_most("data_class", min(ctx.ceiling, PERSONAL_DATA))
    if ctx.reader != MAIN_CHAT:
        where &= Where("sensitivity <> %(private)s", {"private": "private_only"})
    allowed = ctx.spaces
    if spaces is not None:
        allowed = set(spaces) if allowed is None else set(spaces) & set(allowed)
    return where if allowed is None else where & one_of("category", allowed)


def knowledge(ctx: AuthContext) -> Where:
    """Company knowledge. A file without a team is found by nobody but the website: who may read it is not decided."""
    if ctx.reader == WEBSITE:
        return at_most("data_class", PUBLIC) & one_of("folder", ctx.folders)
    if not ctx.memory_on:
        return NOTHING
    ceiling = min(ctx.ceiling, INTERNAL if ctx.reader == ROOM_BOT else PERSONAL_DATA)
    return at_most("data_class", ceiling) & one_of("team", ctx.team_ids)


def history(ctx: AuthContext) -> Where:
    """Old chat turns: the user's own chats, or this room only."""
    if ctx.reader == MAIN_CHAT:
        return equals("chat_kind", "brain") & equals("owner_id", str(ctx.user_id))
    if ctx.reader == ROOM_BOT:
        return equals("chat_kind", "room") & equals("room_id", ctx.room_id)
    return NOTHING


def documents(ctx: AuthContext, files: Collection[Any] = ()) -> Where:
    """Parts of files. For a buddy only ``files``, the ones passed in this call, and only the user's own."""
    if ctx.reader == MAIN_CHAT:
        return equals("owner_id", str(ctx.user_id))
    if ctx.reader == ROOM_BOT:
        return equals("room_id", ctx.room_id)
    if ctx.reader == BUDDY and ctx.memory_on:
        return equals("owner_id", str(ctx.user_id)) & one_of("document_id", files)
    return NOTHING
