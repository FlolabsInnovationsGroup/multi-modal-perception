"""Choose what is worth extracting from an import.

Whole conversations or whole messages are left out, and every one is counted under a reason.
Ids and texts of what remains are not changed, so evidence positions stay valid.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Collection, Sequence
from dataclasses import dataclass, replace

from memory.extraction.types import NormalizedMessage, NormalizedRecord

DUPLICATE_ID = "duplicate_id"  # of a conversation or a message
# Why a conversation was left out.
EXCLUDED_BY_USER = "excluded_by_user"
NO_USER_MESSAGE = "no_user_message"
# Why a message was left out.
EMPTY = "empty"
SYSTEM_OR_TOOL = "system_or_tool"


@dataclass(frozen=True)
class Selection:
    records: tuple[NormalizedRecord, ...]
    conversations_skipped: dict[str, int]  # by reason
    messages_skipped: dict[str, int]  # by reason, in conversations that were not excluded or duplicate


def has_user_message(messages: Sequence[NormalizedMessage]) -> bool:
    return any(message.role == "user" for message in messages)


def _skip_reason(message: NormalizedMessage, seen: set[str]) -> str | None:
    if message.message_id in seen:
        return DUPLICATE_ID
    seen.add(message.message_id)
    if message.role in ("system", "tool"):
        return SYSTEM_OR_TOOL
    return None if message.text.strip() else EMPTY


def select(records: Sequence[NormalizedRecord], excluded: Collection[str] = ()) -> Selection:
    """The conversations and messages to work on, in the order they came.

    ``excluded`` holds the ids of conversations the user left out. A second conversation with an
    id that was already used is skipped: evidence could not say which of the two it came from.
    The same holds for a second message with the same id inside a conversation.
    """
    if isinstance(excluded, str):  # its letters would count as ids, and the conversation would be sent
        raise TypeError("excluded must be a collection of conversation ids, not one string")
    excluded = frozenset(excluded)
    kept, seen = [], set()
    conversations: Counter[str] = Counter()
    messages: Counter[str] = Counter()
    for record in records:
        if record.record_id in excluded:
            conversations[EXCLUDED_BY_USER] += 1
            continue
        if record.record_id in seen:
            conversations[DUPLICATE_ID] += 1
            continue
        seen.add(record.record_id)
        message_ids: set[str] = set()
        reasons = [_skip_reason(message, message_ids) for message in record.messages]
        messages.update(reason for reason in reasons if reason)
        remaining = tuple(message for message, reason in zip(record.messages, reasons) if reason is None)
        if has_user_message(remaining):
            kept.append(replace(record, messages=remaining))
        else:
            conversations[NO_USER_MESSAGE] += 1
    return Selection(tuple(kept), dict(conversations), dict(messages))
