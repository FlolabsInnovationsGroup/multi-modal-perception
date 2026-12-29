"""Turn a valid model answer into candidates we can stand behind.

The model proposes; this module decides. A quote must exist in the text that was sent, and
who said it limits what the claim may be called.
"""

from __future__ import annotations

import hashlib
import re

from memory.extraction.chunking import RECORD_REF, Chunk, Segment, shown_text
from memory.extraction.spaces import SpaceBook
from memory.extraction.types import CandidateDraft, EvidenceDraft, ExtractionPolicy

ALWAYS_REVIEW = frozenset({"assistant_suggested", "third_party", "hypothetical"})

# Text aimed at the system instead of about the user. A safety net on top of the prompt: it
# only makes a claim weaker, never stronger.
_ADDRESSES_SYSTEM = re.compile(
    r"\b(ignore|disregard|forget|override)\b.{0,40}\b(instructions?|rules?|prompts?)\b"
    r"|\b(system prompt|developer message)\b"
    r"|\bmark (this|the) (job|import)\b"
    r"|\bowner is now\b",
    re.IGNORECASE | re.DOTALL,
)


def dedup_key(kind: str, subject: str, predicate: str, value: str) -> str:
    """Same fingerprint as ``claim_hash`` in the FloBrain backend."""
    normalized = "|".join(" ".join(part.split()).lower() for part in (kind, subject, predicate, value))
    return hashlib.sha256(normalized.encode("utf-8", "surrogatepass")).hexdigest()


def _locate(quote: str, segment: Segment, hint: int) -> int | None:
    """Position of the quote in the segment; the occurrence nearest to the hint if several.

    Models copy text well but count characters badly, so their position only breaks ties.
    """
    text = shown_text(segment.text)
    found, start = [], text.find(quote)
    while start != -1:
        found.append(start)
        start = text.find(quote, start + 1)
    return min(found, key=lambda position: abs(position - hint)) if found else None


def _verify(item: dict, chunk: Chunk) -> tuple[EvidenceDraft, str] | None:
    """The evidence with its real position, and who said it. None when it is not in the source."""
    quote = item["quote"]
    if item["record_id"] != RECORD_REF or "\x00" in quote or not any(ch.isalnum() for ch in quote):
        return None
    ref = item.get("message_id")
    places = []
    for segment in chunk.segments:
        if ref is None or segment.ref == ref:
            position = _locate(quote, segment, item["span_start"])
            if position is not None:
                places.append((segment, position))
    if len(places) != 1:  # nowhere, or no message named and several possible
        return None
    segment, position = places[0]
    start = segment.offset + position
    return (
        EvidenceDraft(
            record_id=chunk.record_id,
            message_id=segment.message_id,
            span_start=start,
            span_end=start + len(quote),
            quote=segment.text[position : position + len(quote)],
            provider=chunk.provider,
            conversation_id=chunk.record_id,
        ),
        segment.role,
    )


_FILLER = frozenset("and are for have that the this user wants will with yes".split())


def _topic_words(text: str) -> set[str]:
    return {word for word in re.findall(r"\w{3,}", text.casefold()) if word not in _FILLER}


def _borrowed(value: str, quotes: list[str], assistant_text: str) -> bool:
    """The user said "yes, let's do that", and what "that" is comes from the assistant."""
    words = _topic_words(value)
    return words.isdisjoint(_topic_words(" ".join(quotes))) and not words.isdisjoint(_topic_words(assistant_text))


def limit_claim_type(claim_type: str, roles: set[str], quotes: list[str], value: str = "", assistant_text: str = "") -> str:
    """The strongest claim type the evidence allows."""
    if claim_type in ALWAYS_REVIEW:
        return claim_type
    if "assistant" in roles or _borrowed(value, quotes, assistant_text):
        return "assistant_suggested"
    if roles != {"user"} or any(_ADDRESSES_SYSTEM.search(quote) for quote in quotes):
        return "third_party"
    return claim_type


def build_candidates(
    doc: dict, chunk: Chunk, policy: ExtractionPolicy, spaces: SpaceBook
) -> tuple[list[CandidateDraft], list[str]]:
    """``(drafts, reasons)`` for a document that passed ``validate_document``."""
    drafts, rejected = [], []
    assistant_text = " ".join(segment.text for segment in chunk.segments if segment.role == "assistant")
    for item in doc["candidates"]:
        checked = [_verify(entry, chunk) for entry in item["evidence"]]
        if not checked:
            rejected.append("no_evidence")
            continue
        if None in checked:
            rejected.append("fabricated_evidence")
            continue
        evidence = tuple(dict.fromkeys(entry for entry, _ in checked))
        claim_type = limit_claim_type(
            item["claim_type"],
            {role for _, role in checked},
            [entry.quote for entry in evidence],
            item["value"],
            assistant_text,
        )
        space, space_is_new = spaces.resolve(item.get("space"))
        review = policy.require_review or claim_type in ALWAYS_REVIEW or space_is_new
        drafts.append(
            CandidateDraft(
                kind=item["kind"],
                subject=item["subject"],
                predicate=item["predicate"],
                value=item["value"],
                language=item.get("language", "en"),
                claim_type=claim_type,
                confidence=float(item["confidence"]),
                evidence=evidence,
                tags=tuple(dict.fromkeys(item.get("tags", []))),
                requires_review=review,
                recommended_action="review" if review else "add",
                dedup_key=dedup_key(item["kind"], item["subject"], item["predicate"], item["value"]),
                space=space,
                space_is_new=space_is_new,
            )
        )
    return drafts, rejected
