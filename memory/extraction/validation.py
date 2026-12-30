"""Turn a valid model answer into candidates we can stand behind.

The model proposes; this module decides. A quote must exist in the text that was sent, and
who said it limits what the claim may be called.
"""

from __future__ import annotations

import hashlib

from memory.extraction.attribution import ALWAYS_REVIEW, limit_claim_type, rests_on, takes_from_others
from memory.extraction.chunking import RECORD_REF, Chunk, Segment
from memory.extraction.spaces import SpaceBook
from memory.extraction.types import CandidateDraft, EvidenceDraft, ExtractionPolicy

MAX_EVIDENCE = 10  # per candidate; more adds nothing to a claim


def dedup_key(kind: str, subject: str, predicate: str, value: str) -> str:
    """Same fingerprint as ``claim_hash`` in the FloBrain backend."""
    normalized = "|".join(" ".join(part.split()).lower() for part in (kind, subject, predicate, value))
    return hashlib.sha256(normalized.encode("utf-8", "surrogatepass")).hexdigest()


def _locate(quote: str, segment: Segment, hint: int) -> int | None:
    """Position of the quote in the segment. If it occurs several times: as whole words, then nearest to the hint.

    Models copy text well but count characters badly, so their position only breaks ties.
    """
    text = segment.shown
    found, start = [], text.find(quote)
    while start != -1:
        found.append(start)
        start = text.find(quote, start + 1)

    def splits_word(position: int) -> bool:
        around = text[max(0, position - 1) : position + 1], text[position + len(quote) - 1 : position + len(quote) + 1]
        return any(len(pair) == 2 and pair.isalnum() for pair in around)

    return min(found, key=lambda position: (splits_word(position), abs(position - hint))) if found else None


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


def _said_before(chunk: Chunk, evidence: tuple[EvidenceDraft, ...]) -> str:
    """What everybody but the user said before the last quoted message."""
    quoted = {item.message_id for item in evidence}
    last = max(i for i, segment in enumerate(chunk.segments) if segment.message_id in quoted)
    return "\n".join([chunk.others_before, *(segment.text for segment in chunk.segments[:last] if segment.role != "user")])


def build_candidates(
    doc: dict, chunk: Chunk, policy: ExtractionPolicy, spaces: SpaceBook
) -> tuple[list[CandidateDraft], list[str]]:
    """``(drafts, reasons)`` for a document that passed ``validate_document``."""
    drafts, rejected = [], []
    for item in doc["candidates"]:
        checked = [_verify(entry, chunk) for entry in item["evidence"][:MAX_EVIDENCE]]
        if not checked:
            rejected.append("no_evidence")
            continue
        if None in checked:
            rejected.append("fabricated_evidence")
            continue
        evidence = tuple(dict.fromkeys(entry for entry, _ in checked))
        quotes = [entry.quote for entry in evidence]
        roles = {role for _, role in checked}
        said_before = _said_before(chunk, evidence)
        claim_type = limit_claim_type(item["claim_type"], roles, quotes, item["value"], said_before)
        space, space_is_new = spaces.resolve(item.get("space"))
        review = (
            policy.require_review
            or claim_type in ALWAYS_REVIEW
            or space_is_new
            or not rests_on(item["value"], quotes)
            or takes_from_others(item["value"], quotes, said_before)
        )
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
