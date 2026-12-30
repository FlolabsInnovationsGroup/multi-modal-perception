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
EVERY_TEAM = 0  # how the label "team: all" of a knowledge file is stored; real teams start at 1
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
    if isinstance(values, (str, bytes)):  # its letters would count as values: file 35 would mean files 3 and 5
        raise ValueError(f"{column} must be a list")
    params = {f"{column}_{n}": value for n, value in enumerate(sorted(set(values)))}
    return Where(f"{column} IN ({', '.join(f'%({name})s' for name in params)})", params) if params else NOTHING


def at_most(column: str, value: int) -> Where:
    return Where(f"{column} <= %({column})s", {column: value})


def whole_numbers(values: Iterable[Any]) -> list[int]:
    """Ids of FloBrain's chats, messages and files are whole numbers. Anything else is no id, so it is left out."""
    if isinstance(values, (str, bytes)):
        raise ValueError("ids must be a list")
    texts = {str(value) for value in values}
    return sorted(int(text) for text in texts if text.isascii() and text.isdecimal() and len(text) <= 18)  # fits in 64 bits


def own_space(ctx: AuthContext) -> Where:
    """For the signed-in user's own screens: import jobs, candidates and events of this memory space.

    What the memory pack calls ``jobs_qs``, ``candidates_qs`` and ``events_qs``. Call ``require_scope`` first.
    """
    return equals("space_id", str(ctx.space_id)) if ctx.reader == MAIN_CHAT else NOTHING


def own_records(ctx: AuthContext) -> Where:
    """For the user's own screens: list, open, export. Not for anything that goes to an AI model.

    Contains every data class. Refuses every reader except the signed-in user.
    """
    return own_space(ctx) & one_of("status", VISIBLE_STATUSES)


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
    """Company knowledge: the files of the caller's teams and those for every team.

    A file without a team label is found only by the website of its folder, when it is public (Ahsan, 2026-12-30).
    """
    if ctx.reader == WEBSITE:
        return at_most("data_class", PUBLIC) & one_of("folder", ctx.folders)
    if not ctx.memory_on:
        return NOTHING
    ceiling = min(ctx.ceiling, INTERNAL if ctx.reader == ROOM_BOT else PERSONAL_DATA)
    return at_most("data_class", ceiling) & one_of("team", {EVERY_TEAM, *ctx.team_ids})


def history(ctx: AuthContext) -> Where:
    """Old chat turns: the user's own chats, or this room only."""
    if ctx.reader == MAIN_CHAT:
        return equals("chat_kind", "brain") & equals("owner_id", str(ctx.user_id))
    if ctx.reader == ROOM_BOT:
        return equals("chat_kind", "room") & equals("room_id", ctx.room_id)
    return NOTHING


def documents(ctx: AuthContext, files: Collection[Any] = ()) -> Where:
    """Parts of files: the user's own, or those of this room. ``files`` narrows to these.

    A buddy reads nothing but ``files``, which the user handed over in this call. That is the permission, whatever
    the buddy's ceiling (Ahsan, 2026-12-30), so the ids must come from the platform and never from the buddy.
    """
    named = one_of("document_id", whole_numbers(files))
    if ctx.reader == BUDDY:
        return equals("owner_id", str(ctx.user_id)) & named if ctx.memory_on else NOTHING
    if ctx.reader not in (MAIN_CHAT, ROOM_BOT):
        return NOTHING
    where = equals("owner_id", str(ctx.user_id)) if ctx.reader == MAIN_CHAT else equals("room_id", ctx.room_id)
    return where & named if files else where
