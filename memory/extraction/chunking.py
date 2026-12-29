"""Cut conversations into pieces the model can read, without losing where text came from.

A chunk holds text of one conversation only. A message is split only when it does not fit in
a chunk by itself, and every piece remembers its position in the message.
"""

from __future__ import annotations

import hashlib
import html
import re
from collections.abc import Iterator, Sequence
from dataclasses import dataclass

from memory.extraction.types import NormalizedRecord
from memory.tokens import count_tokens

ROLES = frozenset({"user", "assistant", "system", "tool"})
RECORD_REF = "r1"  # one conversation per chunk
_TAG_START = re.compile(r"<(?=\s*/?\s*record\b)", re.IGNORECASE)
_BREAKS = (re.compile(r"\n\s*\n"), re.compile(r"(?<=[.!?])\s+|\n"), re.compile(r"\s+"))


@dataclass(frozen=True)
class Segment:
    """A piece of one message. The model sees ``ref``, never the real ids."""

    ref: str
    message_id: str
    role: str
    text: str
    offset: int  # where the piece starts in the message


@dataclass(frozen=True)
class Chunk:
    chunk_id: str
    record_id: str
    provider: str
    segments: tuple[Segment, ...]


def shown_text(text: str) -> str:
    """Text as the model sees it. A tag that looks like our delimiter loses its bracket.

    One character replaces one character, so positions stay the same.
    """
    return _TAG_START.sub("\u2039", text)


def render_segment(segment: Segment) -> str:
    return (
        f'<record id="{RECORD_REF}" message="{html.escape(segment.ref)}" role="{html.escape(segment.role)}">\n'
        f"{shown_text(segment.text)}\n</record>"
    )


def _largest_end(text: str, start: int, budget: int) -> int:
    """Furthest end so that ``text[start:end]`` fits. Always moves by at least one character."""
    low, high = start + 1, min(len(text), start + 3 * budget)  # a token is at least a third of a byte
    while low < high:
        middle = (low + high + 1) // 2
        if count_tokens(text[start:middle]) <= budget:
            low = middle
        else:
            high = middle - 1
    return low


def split_text(text: str, budget: int) -> Iterator[tuple[int, int]]:
    """Positions of pieces that fit the budget: at paragraphs, else sentences, else spaces."""
    start = 0
    while start < len(text):
        end = _largest_end(text, start, budget)
        if end < len(text):
            for pattern in _BREAKS:
                cuts = [m.end() for m in pattern.finditer(text, start, end) if m.end() > start + (end - start) // 2]
                if cuts:
                    end = cuts[-1]
                    break
        yield start, end
        start = end


def _chunk(record: NormalizedRecord, segments: list[Segment]) -> Chunk:
    digest = hashlib.sha256(record.record_id.encode("utf-8", "surrogatepass"))
    for segment in segments:
        digest.update(f"\x00{segment.message_id}\x00{segment.offset}\x00{segment.text}".encode("utf-8", "surrogatepass"))
    # The same text always gets the same id, so a retry can be recognised.
    return Chunk(digest.hexdigest()[:16], record.record_id, record.provider, tuple(segments))


def chunk_records(records: Sequence[NormalizedRecord], max_tokens: int) -> list[Chunk]:
    chunks = []
    for record in records:
        current: list[Segment] = []
        used = 0
        for message in record.messages:
            role = message.role if message.role in ROLES else "unknown"
            frame = count_tokens(render_segment(Segment("m999", "", role, "", 0)))
            for start, end in split_text(message.text, max(1, max_tokens - frame)):
                piece = message.text[start:end]
                if not piece.strip():
                    continue
                cost = frame + count_tokens(piece)
                if current and used + cost > max_tokens:
                    chunks.append(_chunk(record, current))
                    current, used = [], 0
                current.append(Segment(f"m{len(current) + 1}", message.message_id, role, piece, start))
                used += cost
        if current:
            chunks.append(_chunk(record, current))
    return chunks
