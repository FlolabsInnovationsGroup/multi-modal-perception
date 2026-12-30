"""Imported conversations in, checked candidates with their source out (roadmap task S2.4).

Filter, hold back sensitive messages, then extract. Parsing the provider's file comes before
this; saving, review and the import job belong to the FloBrain backend.
"""

from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import AsyncIterator, Collection, Iterable, Sequence
from contextlib import aclosing
from dataclasses import dataclass

from memory.extraction.service import INVALID_OUTPUT, UNAVAILABLE, ExtractionService
from memory.extraction.spaces import Space
from memory.extraction.types import ChunkOutcome, ExtractionPolicy, NormalizedRecord
from memory.imports.filters import select
from memory.imports.sensitive import screen


@dataclass(frozen=True)
class ImportPiece:
    """One finished piece of one conversation. ``outcome.error`` says whether it failed."""

    outcome: ChunkOutcome

    @property
    def provider(self) -> str:
        return self.outcome.provider

    @property
    def conversation_id(self) -> str:
        return self.outcome.record_id


@dataclass(frozen=True)
class ImportSummary:
    """Counts and codes only. Always the last thing an import yields, unless it was stopped."""

    conversations_seen: int
    conversations_skipped: dict[str, int]  # by reason
    messages_skipped: dict[str, int]  # by reason
    messages_withheld: int
    withheld_by_category: dict[str, int]  # a message with two categories counts in both
    chunks_total: int
    chunks_failed: dict[str, int]  # by error
    candidates: int
    rejected: dict[str, int]  # by reason
    new_spaces: tuple[str, ...]

    @property
    def failure(self) -> str | None:
        """Set when every piece failed. "unavailable": try again later. "invalid_output": that will not help."""
        if not self.chunks_total or sum(self.chunks_failed.values()) < self.chunks_total:
            return None
        return UNAVAILABLE if UNAVAILABLE in self.chunks_failed else INVALID_OUTPUT


async def import_conversations(
    records: Sequence[NormalizedRecord],
    policy: ExtractionPolicy,
    service: ExtractionService,
    *,
    excluded: Collection[str] = (),
    health_consent: bool = False,
    spaces: Iterable[Space] | None = None,
) -> AsyncIterator[ImportPiece | ImportSummary]:
    """One ``ImportPiece`` per chunk, then one ``ImportSummary``.

    The caller can save each piece and stop in between. A failed piece is yielded with its error
    and the import goes on. ``ExtractionNotAllowed`` is raised before anything is sent.
    """
    # In a thread: a large archive takes many seconds, and other requests must go on meanwhile.
    selection = await asyncio.to_thread(select, records, excluded)
    screened = await asyncio.to_thread(screen, selection.records, health_consent=health_consent)

    total = candidates = 0
    failed: Counter[str] = Counter()
    rejected: Counter[str] = Counter()
    new_spaces: dict[str, None] = {}  # in the order they were proposed
    # One call for the whole import: proposed spaces and their limit live as long as the call.
    async with aclosing(service.extract_chunks(screened.records, policy, spaces)) as outcomes:
        async for outcome in outcomes:
            total += 1
            candidates += len(outcome.drafts)
            rejected.update(outcome.rejected)
            if outcome.error:
                failed[outcome.error] += 1
            new_spaces.update((draft.space, None) for draft in outcome.drafts if draft.space_is_new)
            yield ImportPiece(outcome)

    yield ImportSummary(
        conversations_seen=len(selection.records) + sum(selection.conversations_skipped.values()),
        conversations_skipped={**selection.conversations_skipped, **screened.conversations_skipped},
        messages_skipped=selection.messages_skipped,
        messages_withheld=screened.messages_withheld,
        withheld_by_category=screened.withheld_by_category,
        chunks_total=total,
        chunks_failed=dict(failed),
        candidates=candidates,
        rejected=dict(rejected),
        new_spaces=tuple(new_spaces),
    )
