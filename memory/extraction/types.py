"""Data shapes of extraction, as pinned in the memory pack (03-CONTRACTS 5 and 6, 04-INTERFACES 4).

Added to the pack's shapes: ``space`` and ``space_is_new`` on a candidate, ``ChunkOutcome``,
and ``ExtractionNotAllowed``.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from memory.model import ModelUnavailable


@dataclass(frozen=True)
class NormalizedMessage:
    message_id: str
    role: str  # "user" | "assistant" | "system" | "tool" | "unknown"
    text: str
    timestamp: datetime | None = None
    parent_id: str | None = None


@dataclass(frozen=True)
class NormalizedRecord:
    """One conversation, file or pasted text."""

    record_id: str
    provider: str  # "chatgpt" | "claude" | "gemini" | "flobrain" | "other"
    messages: tuple[NormalizedMessage, ...]
    title: str = ""


@dataclass(frozen=True)
class ExtractionPolicy:
    allow_external_extraction: bool
    require_review: bool = True
    default_sensitivity: str = "normal"
    max_chunk_tokens: int | None = None  # None: the package setting
    allow_new_spaces: bool = True


@dataclass(frozen=True)
class EvidenceDraft:
    """Proof of a claim. ``message.text[span_start:span_end] == quote`` always holds."""

    record_id: str
    message_id: str
    span_start: int
    span_end: int
    quote: str
    provider: str
    conversation_id: str


@dataclass(frozen=True)
class CandidateDraft:
    kind: str
    subject: str
    predicate: str
    value: str
    language: str
    claim_type: str
    confidence: float
    evidence: tuple[EvidenceDraft, ...]
    tags: tuple[str, ...]
    requires_review: bool
    recommended_action: str  # "add" | "review"
    dedup_key: str
    space: str
    space_is_new: bool  # the user does not have this space yet; it needs their approval


@dataclass(frozen=True)
class ChunkOutcome:
    chunk_id: str
    provider: str
    record_id: str  # the conversation; known for a failed chunk too
    drafts: tuple[CandidateDraft, ...] = ()
    rejected: tuple[str, ...] = ()  # one reason code per dropped candidate
    error: str | None = None  # None | "unavailable" | "invalid_output" | "refused"


@dataclass(frozen=True)
class ExtractionOutcome:
    drafts: tuple[CandidateDraft, ...]
    chunks_total: int
    chunks_failed: int
    rejected_candidates: int
    new_spaces: tuple[str, ...]
    diagnostics: tuple[str, ...]  # chunk ids and reason codes, never text
    failed: dict[str, str]  # conversations that were not read completely, with the error


class ExtractionError(Exception):
    """Messages never contain source text or model output."""


class ExtractionUnavailable(ExtractionError, ModelUnavailable):
    """The model could not be reached. Trying again later can work."""


class ExtractionRejected(ExtractionError):
    """The model answered, but every answer was invalid. Trying again will not help."""


class ExtractionNotAllowed(ExtractionError):
    """The policy forbids sending this text to an external model. Nothing was sent."""
