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
from functools import cached_property

from memory.extraction.types import NormalizedRecord
from memory.tokens import count_tokens, fitting_end

ROLES = frozenset({"user", "assistant", "system", "tool"})
OTHERS_KEPT = 20_000  # characters
RECORD_REF = "r1"  # one conversation per chunk
# Also with invisible or full-width signs in between, which a model may read past.
_TAG_START = re.compile("[<\uff1c](?=[^\\w<\uff1c]*+record)", re.IGNORECASE)
_BREAKS = (re.compile(r"\n\s*\n"), re.compile(r"(?<=[.!?])\s+|\n"), re.compile(r"\s+"))


@dataclass(frozen=True)
class Segment:
    """A piece of one message. The model sees ``ref``, never the real ids."""

    ref: str
    message_id: str
    role: str
    text: str
    offset: int  # where the piece starts in the message

    @cached_property
    def shown(self) -> str:
        return shown_text(self.text)


@dataclass(frozen=True)
class Chunk:
    chunk_id: str
    record_id: str
    provider: str
    segments: tuple[Segment, ...]
    others_before: str = ""  # what others said just before this chunk; used by our checks, not sent


def shown_text(text: str) -> str:
    """Text as the model sees it. A tag that looks like our delimiter loses its bracket.

    One character replaces one character, so positions stay the same.
    """
    return _TAG_START.sub("\u2039", text)


def render_segment(segment: Segment) -> str:
    return (
        f'<record id="{RECORD_REF}" message="{html.escape(segment.ref)}" role="{html.escape(segment.role)}">\n'
        f"{segment.shown}\n</record>"
    )


def split_text(text: str, budget: int) -> Iterator[tuple[int, int]]:
    """Positions of pieces that fit the budget: at paragraphs, else sentences, else spaces."""
    start = 0
    while start < len(text):
        end = fitting_end(text, start, budget)
        if end < len(text):
            for pattern in _BREAKS:
                cuts = [m.end() for m in pattern.finditer(text, start, end) if m.end() > start + (end - start) // 2]
                if cuts:
                    end = cuts[-1]
                    break
        yield start, end
        start = end


def _chunk(record: NormalizedRecord, segments: list[Segment], others_before: str) -> Chunk:
    digest = hashlib.sha256(record.record_id.encode("utf-8", "surrogatepass"))
    for segment in segments:
        digest.update(f"\x00{segment.message_id}\x00{segment.offset}\x00{segment.text}".encode("utf-8", "surrogatepass"))
    # The same text always gets the same id, so a retry can be recognised.
    return Chunk(digest.hexdigest()[:16], record.record_id, record.provider, tuple(segments), others_before)


def _others_said(before: str, segments: list[Segment]) -> str:
    """The end of what everybody but the user has said so far."""
    said = "\n".join([before, *(segment.text for segment in segments if segment.role != "user")])
    return said[-OTHERS_KEPT:]


def chunk_records(records: Sequence[NormalizedRecord], max_tokens: int) -> Iterator[Chunk]:
    """One chunk at a time, so a large import does not hold up other requests before it starts."""
    for record in records:
        current: list[Segment] = []
        used, others = 0, ""
        for message in record.messages:
            role = message.role if message.role in ROLES else "unknown"
            frame = count_tokens(render_segment(Segment("m999", "", role, "", 0)))
            for start, end in split_text(message.text, max(1, max_tokens - frame)):
                piece = message.text[start:end]
                if not piece.strip():
                    continue
                cost = frame + count_tokens(piece)
                if current and used + cost > max_tokens:
                    yield _chunk(record, current, others)
                    others = _others_said(others, current)
                    current, used = [], 0
                current.append(Segment(f"m{len(current) + 1}", message.message_id, role, piece, start))
                used += cost
        if current:
            yield _chunk(record, current, others)
