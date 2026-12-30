"""Text in, checked memory candidates out."""

from __future__ import annotations

import asyncio
import logging
from collections import Counter
from collections.abc import AsyncIterator, Iterable, Sequence

from memory.extraction.chunking import Chunk, chunk_records
from memory.extraction.prompts import system_prompt, user_prompt
from memory.extraction.schema import json_schema, tidy, validate_document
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
from memory.model import JsonModel, ModelMisconfigured, ModelRefused, ModelUnavailable
from memory.settings import MemorySettings

logger = logging.getLogger(__name__)

UNAVAILABLE = "unavailable"
INVALID_OUTPUT = "invalid_output"
REFUSED = "refused"  # the model does not accept the request; trying again does not help


async def pause(seconds: float) -> None:
    await asyncio.sleep(seconds)


def clock() -> float:
    return asyncio.get_running_loop().time()


def failed_conversations(outcomes: Iterable[ChunkOutcome]) -> dict[str, str]:
    """Each conversation that lost a piece, once. An outage counts more: that one is worth another try."""
    failed: dict[str, str] = {}
    for outcome in outcomes:
        if outcome.error and failed.get(outcome.record_id) != UNAVAILABLE:
            failed[outcome.record_id] = outcome.error
    return failed


class ExtractionService:
    def __init__(self, client: JsonModel, settings: MemorySettings | None = None) -> None:
        self._client = client
        self._settings = settings or MemorySettings.from_env()

    def _space_book(self, policy: ExtractionPolicy, spaces: Iterable[Space] | None) -> SpaceBook:
        return SpaceBook(spaces, max_new=self._settings.max_new_spaces if policy.allow_new_spaces else 0)

    async def extract_chunks(
        self, records: Sequence[NormalizedRecord], policy: ExtractionPolicy, spaces: Iterable[Space] | None = None
    ) -> AsyncIterator[ChunkOutcome]:
        """One result per chunk, so a caller can save progress and stop between chunks.

        A failed chunk is reported in its result and does not stop the others. ``spaces`` are
        the user's current spaces; without them the starter list is used. The rest is reported as
        failed without asking the model again after ``outage_chunks`` outages or refusals in a row,
        and after ``extract_deadline_s``: what is finished by then was paid for and must not be lost.

        Raises ``ModelMisconfigured`` when no chunk can work: a wrong key, or a model that has refused
        every request so far. When that starts in the middle, the rest is reported as unavailable.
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
            failed=failed_conversations(outcomes),
        )

    async def _run(self, records, policy: ExtractionPolicy, book: SpaceBook) -> AsyncIterator[ChunkOutcome]:
        # Before anything is sent. Private-only text never goes to an external model (ADR-017).
        if not policy.allow_external_extraction or policy.default_sensitivity == "private_only":
            raise ExtractionNotAllowed("The policy does not allow sending this text to an external model.")
        outages = refusals = 0
        answered = broken = False
        limit, deadline = self._settings.outage_chunks, clock() + self._settings.extract_deadline_s
        for chunk in chunk_records(records, policy.max_chunk_tokens or self._settings.max_chunk_tokens):
            if broken or refusals >= limit or outages >= limit or clock() >= deadline:
                error = REFUSED if refusals >= limit else UNAVAILABLE
                yield ChunkOutcome(chunk.chunk_id, chunk.provider, chunk.record_id, error=error)
                continue
            try:
                outcome = await self._extract_chunk(chunk, policy, book)
            except ModelMisconfigured as exc:
                if not answered:
                    raise
                logger.error("The memory model stopped working during an import: %s", exc)
                broken, outcome = True, ChunkOutcome(chunk.chunk_id, chunk.provider, chunk.record_id, error=UNAVAILABLE)
            outages = outages + 1 if outcome.error == UNAVAILABLE else 0
            refusals = refusals + 1 if outcome.error == REFUSED else 0
            answered = answered or outcome.error in (None, INVALID_OUTPUT)
            if refusals >= limit and not answered:
                raise ModelMisconfigured("the model refuses every request")
            yield outcome

    def _wait(self, exc: Exception, attempt: int) -> float:
        """Seconds before the next try: what the provider asked for, else longer each time."""
        asked = exc.retry_after if isinstance(exc, ModelUnavailable) else None
        seconds = self._settings.retry_wait_ms / 1000 * 2 ** (attempt - 1) if asked is None else asked
        return min(seconds, self._settings.retry_wait_max_ms / 1000)

    async def _extract_chunk(self, chunk: Chunk, policy: ExtractionPolicy, book: SpaceBook) -> ChunkOutcome:
        prompt = user_prompt(chunk, book.spaces)
        error = INVALID_OUTPUT
        for attempt in range(1, self._settings.extract_attempts + 1):
            try:
                async with asyncio.timeout(self._settings.extract_timeout_s):
                    doc = await self._client.complete_json(
                        system=system_prompt(self._settings.max_candidates_per_chunk), user=prompt, schema=json_schema(), timeout_s=self._settings.extract_timeout_s
                    )
            except ModelMisconfigured:
                raise
            except ModelRefused:  # one text alone can cause this, so it does not end the import
                logger.warning("Extraction chunk %s: the model refused the request", chunk.chunk_id)
                return ChunkOutcome(chunk.chunk_id, chunk.provider, chunk.record_id, error=REFUSED)
            except ValueError as exc:
                error, problems, cause = INVALID_OUTPUT, 1, type(exc).__name__
            except Exception as exc:  # noqa: BLE001 - one failed call must not end a whole import
                error, problems, cause = UNAVAILABLE, 0, type(exc).__name__
                if attempt < self._settings.extract_attempts:
                    await pause(self._wait(exc, attempt))
            else:
                found = validate_document(
                    tidy(doc), chunk_id=chunk.chunk_id, max_candidates=self._settings.max_candidates_per_chunk
                )
                if not found:
                    drafts, rejected = build_candidates(doc, chunk, policy, book)
                    return ChunkOutcome(chunk.chunk_id, chunk.provider, chunk.record_id, tuple(drafts), tuple(rejected))
                error, problems, cause = INVALID_OUTPUT, len(found), "schema"
            # The type only: a message could repeat the text.
            logger.warning(
                "Extraction chunk %s attempt %d: %s (%s), %d problem(s)", chunk.chunk_id, attempt, error, cause, problems
            )
        return ChunkOutcome(chunk.chunk_id, chunk.provider, chunk.record_id, error=error)
