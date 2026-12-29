"""Open the original messages behind short memories: the quotes, with the text around them."""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Protocol

from memory.extraction.types import EvidenceDraft, NormalizedMessage
from memory.settings import MemorySettings
from memory.tokens import count_tokens

logger = logging.getLogger(__name__)

MISSING = "missing"  # deleted, or not there for this reader
CHANGED = "changed"  # the message no longer holds the quote at that place
NO_ROOM = "no_room"  # the quote does not fit in the token limit
UNAVAILABLE = "unavailable"  # the store failed; trying again can work

# "4,500", "12.5" and "12 500" are one number each.
_NUMBER = re.compile(r"\d+(?:[.,' \u00a0\u202f]\d{3}(?!\d)|[.,]\d+)*")
_NUMBER_SIGNS = ".,' \u00a0\u202f"


@dataclass(frozen=True)
class SourceRef:
    provider: str
    record_id: str
    message_id: str


class OriginalStore(Protocol):
    async def load_messages(self, refs: Sequence[SourceRef]) -> Mapping[SourceRef, NormalizedMessage]:
        """The messages this reader may see. A deleted or forbidden one is left out of the answer.

        Raises when the store cannot be read, so that an outage never looks like a deletion.
        """


@dataclass(frozen=True)
class Passage:
    """Part of one original: ``message.text[start:start + len(text)] == text``."""

    source: SourceRef
    role: str  # who wrote it: what the assistant said is not the user's fact here either
    start: int
    text: str
    quotes: tuple[EvidenceDraft, ...]


@dataclass(frozen=True)
class NotOpened:
    evidence: EvidenceDraft
    reason: str


@dataclass(frozen=True)
class OpenedOriginals:
    passages: tuple[Passage, ...] = ()
    not_opened: tuple[NotOpened, ...] = ()


def source_of(item: EvidenceDraft) -> SourceRef:
    return SourceRef(item.provider, item.record_id, item.message_id)


def _number_across(text: str, at: int) -> tuple[int, int]:
    """Start and end of the number that a cut at this position would split, else the position."""
    begin = at
    while begin and (text[begin - 1].isdecimal() or text[begin - 1] in _NUMBER_SIGNS):
        begin -= 1
    for number in _NUMBER.finditer(text, begin):
        if number.start() >= at:
            break
        if number.end() > at:
            return number.span()
    return at, at


def _widen(text: str, start: int, end: int, budget: int) -> tuple[int, int]:
    """The quote with as much text on both sides as fits, without half words at the edges."""
    low, high = 0, min(max(start, len(text) - end), 3 * budget)  # a character costs a third of a token or more
    while low < high:
        middle = (low + high + 1) // 2
        if count_tokens(text[max(0, start - middle) : end + middle]) <= budget:
            low = middle
        else:
            high = middle - 1
    left, right = max(0, start - low), min(len(text), end + low)
    # Text without spaces stays as it was cut, except inside a number: half of it is a wrong number.
    if left > 0 and not text[left - 1].isspace() and (gap := re.search(r"\s", text[left:start])):
        left += gap.end()
    if right < len(text) and not text[right].isspace() and (gap := re.search(r"\s\S*$", text[end:right])):
        right = end + gap.start()
    return min(start, _number_across(text, left)[1]), max(end, _number_across(text, right)[0])


def _joined(windows: Iterable[tuple[int, int]]) -> list[tuple[int, int]]:
    """Overlapping windows become one, so no text is returned twice."""
    joined: list[tuple[int, int]] = []
    for start, end in sorted(windows):
        if joined and start <= joined[-1][1]:
            joined[-1] = (joined[-1][0], max(end, joined[-1][1]))
        else:
            joined.append((start, end))
    return joined


def _cost(text: str, windows: Iterable[tuple[int, int]]) -> int:
    return sum(count_tokens(text[start:end]) for start, end in windows)


async def open_originals(
    evidence: Iterable[EvidenceDraft], store: OriginalStore, settings: MemorySettings | None = None
) -> OpenedOriginals:
    """Text around each quote, ``originals_tokens`` at most for the whole call.

    Pass the evidence of one short memory, or of several, most important first. Quotes get their
    room before any surrounding text does. Whatever could not be opened is reported with a
    reason. Never raises for a failing store: the short memories stay usable without originals.
    """
    settings = settings or MemorySettings.from_env()
    wanted = tuple(dict.fromkeys(evidence))
    refs = tuple(dict.fromkeys(source_of(item) for item in wanted))
    if not refs:
        return OpenedOriginals()
    try:
        async with asyncio.timeout(settings.store_timeout_ms / 1000):
            found = dict(await store.load_messages(refs))
    except Exception as exc:  # noqa: BLE001 - reported for every quote below
        # The type only: a message could repeat the text.
        logger.warning("Originals not opened: %s, %d message(s)", type(exc).__name__, len(refs))
        return OpenedOriginals(not_opened=tuple(NotOpened(item, UNAVAILABLE) for item in wanted))

    spare = settings.originals_tokens
    problems: dict[EvidenceDraft, str] = {}
    quoted: dict[SourceRef, list[tuple[int, int]]] = {}
    for item in wanted:
        ref = source_of(item)
        message = found.get(ref)
        if message is None:
            problems[item] = MISSING
        elif not isinstance(message.text, str) or message.text[item.span_start : item.span_end] != item.quote:
            problems[item] = CHANGED
        else:
            # Overlapping quotes share their text, so only what a quote adds is counted.
            before = quoted.get(ref, [])
            together = _joined([*before, (item.span_start, item.span_end)])
            added = _cost(message.text, together) - _cost(message.text, before)
            if added <= spare:
                quoted[ref] = together
                spare -= added

    # Shortest message first: what it does not need goes to the longer ones.
    chosen = [(ref, start, end) for ref, spans in quoted.items() for start, end in spans]
    chosen.sort(key=lambda span: len(found[span[0]].text))
    windows: dict[SourceRef, list[tuple[int, int]]] = {}
    for index, (ref, quote_start, quote_end) in enumerate(chosen):
        text = found[ref].text
        quote_cost = count_tokens(text[quote_start:quote_end])
        start, end = _widen(text, quote_start, quote_end, quote_cost + spare // (len(chosen) - index))
        spare -= count_tokens(text[start:end]) - quote_cost
        windows.setdefault(ref, []).append((start, end))

    passages = []
    for ref in refs:
        for start, end in _joined(windows.get(ref, ())):
            quotes = tuple(
                item for item in wanted
                if item not in problems and source_of(item) == ref and start <= item.span_start and item.span_end <= end
            )
            passages.append(Passage(ref, found[ref].role, start, found[ref].text[start:end], quotes))
    opened = {item for passage in passages for item in passage.quotes}
    return OpenedOriginals(
        tuple(passages),
        tuple(NotOpened(item, problems.get(item, NO_ROOM)) for item in wanted if item not in opened),
    )
