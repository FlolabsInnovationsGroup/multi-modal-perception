"""Stand-ins for the extraction model and the labelled records. No network, invented data only."""

import json
import re
from pathlib import Path

from memory.extraction import service
from memory.extraction.quality import Label
from memory.extraction.types import NormalizedMessage, NormalizedRecord

GOLDEN = Path(__file__).parent / "memory_golden" / "extraction.jsonl"


def record(*messages, record_id="conv-1", provider="chatgpt"):
    """``record(("user", "Hi"), ("assistant", "Hello"))``"""
    return NormalizedRecord(
        record_id=record_id,
        provider=provider,
        messages=tuple(NormalizedMessage(f"{record_id}-msg-{i}", role, text) for i, (role, text) in enumerate(messages)),
    )


def candidate(quote, *, message_id="m1", **changes):
    """One valid candidate as a model would write it, with a wrong position on purpose."""
    return {
        "kind": "fact", "subject": "user", "predicate": "says", "value": quote or "x", "language": "en",
        "claim_type": "explicit", "confidence": 0.9, "space": "other", "tags": [],
        "evidence": [{"record_id": "r1", "message_id": message_id, "span_start": 0, "span_end": 1, "quote": quote}],
        **changes,
    }


def chunk_id_of(user_prompt):
    return re.match(r"chunk_id: (\S+)", user_prompt)[1]


def document(user_prompt, *candidates, **changes):
    return {"schema_version": "1.0", "chunk_id": chunk_id_of(user_prompt), "candidates": list(candidates), **changes}


class FakeExtractionClient:
    """Answers with ``respond(user_prompt)``; raises it when it is an exception."""

    def __init__(self, respond):
        self.respond = respond
        self.calls = []

    async def complete_json(self, *, system, user, schema, timeout_s):
        self.calls.append({"system": system, "user": user, "schema": schema, "timeout_s": timeout_s})
        answer = self.respond(user)
        if isinstance(answer, Exception):
            raise answer
        return answer


def answering(*candidates):
    """A model that returns these candidates for every chunk."""
    return FakeExtractionClient(lambda user: document(user, *candidates))


def load_golden():
    """``[(record, labels, expected)]``; positions are computed from the quotes."""
    loaded = []
    for line in GOLDEN.read_text(encoding="utf-8").splitlines():
        row = json.loads(line)
        rec = record(*row["messages"], record_id=row["id"])
        labels = []
        for index, quote, _kind, claim_type, space in row["expected"]:
            start = rec.messages[index].text.index(quote)
            labels.append(Label(rec.record_id, rec.messages[index].message_id, start, start + len(quote), claim_type, space))
        loaded.append((rec, labels, row["expected"]))
    return loaded


async def _no_pause(seconds):
    PAUSES.append(seconds)


# Tests do not wait between two tries; what would have been waited is kept here.
PAUSES = []
service.pause = _no_pause
