"""How much of the conversation goes to the model, decided for each question (guide p16,
Memory changes 22 to 27).

The last four turns are always kept. Older turns are then read newest first, a page at a time,
until the recent share of the ceiling is full; a short lookup does not need them, so it stops at
the four. Summaries of older blocks follow, within their own share. The whole chat is never read.

A turn above the model path is left out and counted; no label counts as D2 (guide p12, rule 6),
which matters on a path whose provider may train on what it gets. Four very large turns are cut to
fit rather than breaking the ceiling. A buddy gets no history here: the Super-Agent passes it the
last turns itself. The website chat gets this visit's turns and no summaries. When page after page
holds nothing this path may receive, the reading still stops after a fixed number of pages.

A slow or failing read ends the reading: what was read so far is kept, and the name of the
fallback is noted for the log.
"""
from __future__ import annotations

import time
from dataclasses import replace
from typing import Any, Callable, Optional

from .. import textutil
from ..contracts import AccessScope, ChatRef, HistoryBlock, MemoryPort, ModelInfo, Summary, Turn, parse_data_class, spaces_of
from ..settings import RetrievalSettings
from .budget import Deadline, cut_to_tokens, tokens_of, within

FIRST_SEQ = 1                          # the position of a chat's first turn (contracts.Turn)
FALLBACK_HISTORY = "history"
FALLBACK_SUMMARIES = "summaries"


def clean_turns(rows: Any) -> list[Turn]:
    """The rows that are turns, each with a label that can be compared. What a store hands back is data: a
    label in another spelling ("D1") is read, and one that is missing or cannot be read counts as D2."""
    return [replace(t, data_class=parse_data_class(t.data_class), buddies=spaces_of(t.buddies) or (),
                    memory_spaces=spaces_of(t.memory_spaces)) for t in _rows(rows)
            if isinstance(t, Turn) and isinstance(t.id, str) and isinstance(t.seq, int) and isinstance(t.role, str)
            and isinstance(t.text, str)]


def clean_summaries(rows: Any) -> list[Summary]:
    """The rows that are summaries, read in the same way."""
    return [replace(s, data_class=parse_data_class(s.data_class), memory_spaces=spaces_of(s.memory_spaces))
            for s in _rows(rows)
            if isinstance(s, Summary) and isinstance(s.id, str) and isinstance(s.first_seq, int)
            and isinstance(s.last_seq, int) and isinstance(s.text, str)]


def before_message(turns: list[Turn], message: str) -> tuple[list[Turn], Optional[str]]:
    """The turns that came before the message being answered, and the id of that message when the store has it
    already. A server may store a message before it asks for the answer or after: a last turn by the user that
    says the same is the message itself."""
    newest = max(turns, key=lambda t: t.seq, default=None)
    if newest is None or newest.role == "assistant" or not message or newest.text.split() != message.split():
        return turns, None
    return [t for t in turns if t is not newest], newest.id


def _rows(rows: Any) -> list[Any]:
    if not isinstance(rows, (list, tuple)):
        raise TypeError("the port did not return a list")
    return list(rows)


def turn_tokens(turn: Turn) -> int:
    """A turn as it is counted: its role label and its text."""
    return tokens_of(f"{turn.role}: {turn.text}")


def _cut_turn(turn: Turn, limit: int) -> Optional[Turn]:
    """The turn cut to at most `limit` tokens, or None when not even its label fits."""
    room = limit - tokens_of(f"{turn.role}: ")
    if room <= 0:
        return None
    return turn if turn_tokens(turn) <= limit else replace(turn, text=cut_to_tokens(turn.text, room))


def cut_to_fit(turns: list[Turn], budget_tokens: int) -> list[Turn]:
    """The turns, in the order given, inside the budget. When they are too large the room is shared
    out evenly: a small turn stays whole and what it does not use goes to the larger ones."""
    if sum(turn_tokens(t) for t in turns) <= budget_tokens:
        return list(turns)
    left = max(budget_tokens, 0)
    smallest_first = sorted(range(len(turns)), key=lambda n: (turn_tokens(turns[n]), n))
    fitted: dict[int, Turn] = {}
    for done, n in enumerate(smallest_first):
        cut = _cut_turn(turns[n], left // (len(turns) - done))
        if cut is not None:
            fitted[n] = cut
            left -= turn_tokens(cut)
    return [fitted[n] for n in sorted(fitted)]


class _ChatReader:
    """Reads one chat newest first, a page at a time, and never past the time left."""

    def __init__(self, chat: ChatRef, memory: MemoryPort, scope: AccessScope, model: ModelInfo,
                 cfg: RetrievalSettings, deadline: Deadline, fallbacks: list[str]) -> None:
        self.chat, self.memory, self.scope, self.model = chat, memory, scope, model
        self.page = max(cfg.history_page, cfg.recent_turns_kept)
        self.pages_left = max(cfg.history_max_pages, 1)
        self.deadline = deadline
        self.fallbacks = fallbacks
        self.before: Optional[int] = None
        self.finished = False
        self.left_out = 0
        self.seen: set[str] = set()
        self.waiting: list[Turn] = []

    async def next(self) -> Optional[Turn]:
        """The next older turn this model path may receive, or None at the start of the chat."""
        while not self.waiting and not self.finished:
            await self._load()
        return self.waiting.pop(0) if self.waiting else None

    async def _load(self) -> None:
        try:
            page = await within(lambda: self.memory.recent_turns(self.chat, self.scope, before_seq=self.before,
                                                                 limit=self.page), self.deadline.left())
            fresh = sorted((t for t in clean_turns(page) if self._is_new(t)), key=lambda t: -t.seq)[:self.page]
        except Exception:                 # a store that fails or is too slow: keep what was read
            self.finished = True
            self.fallbacks.append(FALLBACK_HISTORY)
            return
        if not fresh:
            self.finished = True
            return
        self.before = fresh[-1].seq
        self.pages_left -= 1           # counted whether or not a turn of it may be used
        self.finished = len(fresh) < self.page or self.before <= FIRST_SEQ or self.pages_left <= 0
        for turn in fresh:
            self.seen.add(turn.id)
            if turn.data_class > self.model.max_data_class or turn.private and self.model.external:
                self.left_out += 1
            else:
                self.waiting.append(turn)

    def _is_new(self, turn: Turn) -> bool:
        return turn.id not in self.seen and (self.before is None or turn.seq < self.before)


async def _summaries(chat: ChatRef, before_seq: int, room: int, *, memory: MemoryPort, scope: AccessScope,
                     model: ModelInfo, cfg: RetrievalSettings, deadline: Deadline,
                     fallbacks: list[str]) -> tuple[list[Summary], int, int]:
    """Summaries of the blocks before the kept turns, newest block first, while they fit; their
    tokens; and how many were left out. A summary is labelled like the turns it covers, so one that
    holds an answer above the model path is left out just as that answer would be."""
    try:
        rows = await within(lambda: memory.summaries(chat, scope, before_seq=before_seq), deadline.left())
        older = sorted((s for s in clean_summaries(rows) if s.last_seq < before_seq), key=lambda s: (-s.last_seq, s.id))
        allowed = [s for s in older if s.data_class <= model.max_data_class and not (s.private and model.external)]
    except Exception:
        fallbacks.append(FALLBACK_SUMMARIES)
        return [], 0, 0
    kept: list[Summary] = []
    used = 0
    for summary in allowed:
        cost = tokens_of(summary.text) + cfg.item_overhead_tokens
        if used + cost > room:
            break
        kept.append(summary)
        used += cost
    return kept[::-1], used, len(older) - len(allowed)


async def assemble(chat: Optional[ChatRef], question: str, budget_tokens: int, *, memory: MemoryPort,
                   scope: AccessScope, model: ModelInfo, cfg: RetrievalSettings, timeout_s: Optional[float] = None,
                   clock: Callable[[], float] = time.monotonic,
                   fallbacks: Optional[list[str]] = None) -> HistoryBlock:
    """The history block for one question, never larger than `budget_tokens`. `fallbacks` collects
    the names of the reads that failed. Never raises for a failing store."""
    notes = fallbacks if fallbacks is not None else []
    if chat is None or scope.reader == "buddy" or budget_tokens <= 0:
        return HistoryBlock()
    deadline = Deadline(clock, timeout_s)
    reader = _ChatReader(chat, memory, scope, model, cfg, deadline, notes)

    newest: list[Turn] = []
    while len(newest) < cfg.recent_turns_kept and (turn := await reader.next()) is not None:
        newest.append(turn)
    turns = cut_to_fit(newest, budget_tokens)
    used = sum(turn_tokens(t) for t in turns)

    if not textutil.is_short_lookup(question, cfg.short_lookup_words) and len(turns) == len(newest):
        share = int(budget_tokens * cfg.history_recent_share)
        while (turn := await reader.next()) is not None and used + turn_tokens(turn) <= share:
            turns.append(turn)
            used += turn_tokens(turn)

    summaries: list[Summary] = []
    left_out = 0
    room = min(int(budget_tokens * cfg.history_summary_share), budget_tokens - used)
    if turns and room > 0 and scope.reader != "website" and turns[-1].seq > FIRST_SEQ:
        summaries, cost, left_out = await _summaries(chat, turns[-1].seq, room, memory=memory, scope=scope, model=model,
                                                     cfg=cfg, deadline=deadline, fallbacks=notes)
        used += cost
    return HistoryBlock(recent=turns[::-1], summaries=summaries, tokens=used, left_out=reader.left_out + left_out)
