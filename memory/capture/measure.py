"""Measure whether short memories plus opened originals keep the details that answers need."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass

from memory.capture.compression import claim_text, is_thin, words
from memory.capture.originals import SourceRef, open_originals
from memory.extraction.types import CandidateDraft, NormalizedMessage
from memory.settings import MemorySettings


@dataclass(frozen=True)
class DetailCase:
    key: str
    question: str
    details: tuple[str, ...]  # words a good answer needs, as the originals write them
    memories: tuple[CandidateDraft, ...]
    originals: Mapping[SourceRef, NormalizedMessage]  # every message about it, cited or not


@dataclass(frozen=True)
class DetailReport:
    details: int
    short_only: float  # share of details found
    short_and_opened: float
    originals_only: float
    opened: int  # questions for which originals were opened
    worse: tuple[str, ...]  # questions that lost a detail the originals have

    @property
    def as_good(self) -> bool:
        """The acceptance rule: no question lost anything, so an average cannot hide a loss."""
        return not self.worse


class _CaseStore:
    def __init__(self, originals: Mapping[SourceRef, NormalizedMessage]) -> None:
        self._originals = originals

    async def load_messages(self, refs: Sequence[SourceRef]) -> Mapping[SourceRef, NormalizedMessage]:
        return {ref: self._originals[ref] for ref in refs if ref in self._originals}


def _found(details: Iterable[str], texts: Iterable[str]) -> set[str]:
    """Details whose words stand together in one of the texts. "14" is not found in "2014"."""
    spaced = [f" {' '.join(words(text))} " for text in texts]
    return {detail for detail in details if any(f" {' '.join(words(detail))} " in text for text in spaced)}


async def measure_detail(cases: Iterable[DetailCase], settings: MemorySettings | None = None) -> DetailReport:
    """Originals are opened as they are for a real answer: only behind memories that are too thin.

    The originals alone are counted in full, without a token limit, which is the strictest
    comparison. No model is called: this measures what an answer could use, not the answer.
    """
    settings = settings or MemorySettings.from_env()
    total = short = combined = full = opened = 0
    worse = []
    for case in cases:
        details = set(case.details)
        if not details or not all(words(detail) for detail in details):
            raise ValueError("every question needs details, and every detail needs a word")
        claims = [claim_text(memory) for memory in case.memories]
        thin = [item for memory in case.memories if is_thin(case.question, memory) for item in memory.evidence]
        result = await open_originals(thin, _CaseStore(case.originals), settings)
        in_short = _found(details, claims)
        in_both = _found(details, [*claims, *(passage.text for passage in result.passages)])
        in_originals = _found(details, [message.text for message in case.originals.values()])
        total += len(details)
        short += len(in_short)
        combined += len(in_both)
        full += len(in_originals)
        opened += bool(result.passages)
        if in_originals - in_both:
            worse.append(case.key)
    if not total:
        raise ValueError("nothing to measure")
    return DetailReport(total, short / total, combined / total, full / total, opened, tuple(worse))
