"""Text in, checked memory candidates out."""

from __future__ import annotations

import asyncio
import logging
from collections import Counter
from collections.abc import AsyncIterator, Iterable, Sequence
from typing import Protocol

from memory.extraction.chunking import Chunk, chunk_records
from memory.extraction.prompts import SYSTEM_PROMPT, user_prompt
from memory.extraction.schema import json_schema, validate_document
from memory.extraction.spaces import Space, SpaceBook
from memory.extraction.types import (
    ChunkOutcome,
    ExtractionNotAllowed,
    ExtractionOutcome,
    ExtractionPolicy,
    ExtractionRejected,
    ExtractionUnavailable,
    NormalizedRecord,
)
from memory.extraction.validation import build_candidates
from memory.settings import MemorySettings

logger = logging.getLogger(__name__)

UNAVAILABLE = "unavailable"
INVALID_OUTPUT = "invalid_output"


class ExtractionModelClient(Protocol):
    async def complete_json(self, *, system: str, user: str, schema: dict, timeout_s: int) -> dict:
        """The model's JSON answer.

        Raises ``ExtractionUnavailable`` when the model cannot be reached and ``ValueError``
        when the answer is not JSON.
        """


class ExtractionService:
    def __init__(self, client: ExtractionModelClient, settings: MemorySettings | None = None) -> None:
        self._client = client
        self._settings = settings or MemorySettings.from_env()

    def _space_book(self, policy: ExtractionPolicy, spaces: Iterable[Space] | None) -> SpaceBook:
        return SpaceBook(spaces, max_new=self._settings.max_new_spaces if policy.allow_new_spaces else 0)

    async def extract_chunks(
        self, records: Sequence[NormalizedRecord], policy: ExtractionPolicy, spaces: Iterable[Space] | None = None
    ) -> AsyncIterator[ChunkOutcome]:
        """One result per chunk, so a caller can save progress and stop between chunks.

        A failed chunk is reported in its result and does not stop the others. ``spaces`` are
        the user's current spaces; without them the starter list is used.
        """
        async for outcome in self._run(records, policy, self._space_book(policy, spaces)):
            yield outcome

    async def extract(
        self, records: Sequence[NormalizedRecord], policy: ExtractionPolicy, spaces: Iterable[Space] | None = None
    ) -> ExtractionOutcome:
        """Everything at once. Raises only when no chunk could be used."""
        book = self._space_book(policy, spaces)
        outcomes = [outcome async for outcome in self._run(records, policy, book)]
        failed = [outcome for outcome in outcomes if outcome.error]
        if outcomes and len(failed) == len(outcomes):
            if any(outcome.error == UNAVAILABLE for outcome in failed):
                raise ExtractionUnavailable("The extraction model is unavailable.")
            raise ExtractionRejected("Every answer of the extraction model was invalid.")
        diagnostics = []
        for outcome in outcomes:
            if outcome.error:
                diagnostics.append(f"{outcome.chunk_id}: {outcome.error}")
            diagnostics += [f"{outcome.chunk_id}: {count} {reason}" for reason, count in Counter(outcome.rejected).items()]
        return ExtractionOutcome(
            drafts=tuple(draft for outcome in outcomes for draft in outcome.drafts),
            chunks_total=len(outcomes),
            chunks_failed=len(failed),
            rejected_candidates=sum(len(outcome.rejected) for outcome in outcomes),
            new_spaces=book.new_spaces,
            diagnostics=tuple(diagnostics),
        )

    async def _run(self, records, policy: ExtractionPolicy, book: SpaceBook) -> AsyncIterator[ChunkOutcome]:
        # Before anything is sent. Private-only text never goes to an external model (ADR-017).
        if not policy.allow_external_extraction or policy.default_sensitivity == "private_only":
            raise ExtractionNotAllowed("The policy does not allow sending this text to an external model.")
        for chunk in chunk_records(records, policy.max_chunk_tokens or self._settings.max_chunk_tokens):
            yield await self._extract_chunk(chunk, policy, book)

    async def _extract_chunk(self, chunk: Chunk, policy: ExtractionPolicy, book: SpaceBook) -> ChunkOutcome:
        prompt = user_prompt(chunk, book.spaces)
        error = INVALID_OUTPUT
        for attempt in range(1, self._settings.extract_attempts + 1):
            try:
                async with asyncio.timeout(self._settings.extract_timeout_s):
                    doc = await self._client.complete_json(
                        system=SYSTEM_PROMPT, user=prompt, schema=json_schema(), timeout_s=self._settings.extract_timeout_s
                    )
            except (ExtractionUnavailable, TimeoutError):
                error, problems = UNAVAILABLE, 0
            except ValueError:
                error, problems = INVALID_OUTPUT, 1
            else:
                found = validate_document(
                    doc, chunk_id=chunk.chunk_id, max_candidates=self._settings.max_candidates_per_chunk
                )
                if not found:
                    drafts, rejected = build_candidates(doc, chunk, policy, book)
                    return ChunkOutcome(chunk.chunk_id, tuple(drafts), tuple(rejected))
                error, problems = INVALID_OUTPUT, len(found)
            logger.warning("Extraction chunk %s attempt %d: %s, %d problem(s)", chunk.chunk_id, attempt, error, problems)
        return ChunkOutcome(chunk.chunk_id, error=error)
