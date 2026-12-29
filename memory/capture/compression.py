"""Many mentions of one claim become one short memory that points at all of its sources.

Nothing is deleted here: the originals stay with the caller.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import astuple, replace

from memory.extraction.attribution import ALWAYS_REVIEW
from memory.extraction.spaces import OTHER, space_key
from memory.extraction.types import CandidateDraft

# Strongest first.
CLAIM_STRENGTH = ("explicit", "inferred", "imported_summary", "hypothetical", "assistant_suggested", "third_party")

# Words that say nothing about the topic. "when", "where", "why", "how" and "not" are left out on
# purpose: they ask for a detail, and a short memory often lacks it.
_SMALL_WORDS = frozenset(
    "a about am an and any are as at be been by can could did do does for from had has have i in is it its me my "
    "of on or our s shall should some that the their them there these they this to us user was we were what which "
    "who whom whose will with would you your".split()
)


def words(text: str) -> list[str]:
    return re.findall(r"[^\W_]+", text.casefold())


def claim_text(memory: CandidateDraft) -> str:
    """The short memory as text, without its quotes."""
    return f"{memory.subject} {memory.predicate} {memory.value}"


def _merge(parts: Sequence[CandidateDraft]) -> CandidateDraft:
    votes = Counter(part.space for part in parts)
    space = min(votes, key=lambda name: (space_key(name) == OTHER, -votes[name], name))
    space_is_new = all(part.space_is_new for part in parts if part.space == space)
    claim_type = min((part.claim_type for part in parts), key=CLAIM_STRENGTH.index)
    review = (
        any(part.requires_review or part.recommended_action == "review" for part in parts)
        or any(part.claim_type in ALWAYS_REVIEW for part in parts)
        or space_is_new
        or len(votes) > 1
    )
    # The parts differ at most in case and spacing, so any fixed choice of wording will do.
    wording = min(parts, key=lambda part: (part.kind, part.subject, part.predicate, part.value, part.language))
    return replace(
        wording,
        claim_type=claim_type,
        confidence=min(part.confidence for part in parts if part.claim_type == claim_type),
        evidence=tuple(sorted({item for part in parts for item in part.evidence}, key=astuple)),
        tags=tuple(sorted({tag for part in parts for tag in part.tags})),
        requires_review=review,
        recommended_action="review" if review else "add",
        space=space,
        space_is_new=space_is_new,
    )


def merge_candidates(candidates: Iterable[CandidateDraft]) -> tuple[CandidateDraft, ...]:
    """One short memory per ``dedup_key``. The order of the input makes no difference.

    A merge is never stronger than its strongest part, which has passed the evidence rules alone:

    - claim type: the strongest. What the user said themselves stays their fact when the assistant
      repeats it; what only others said never becomes one.
    - confidence: the lowest among the parts of that type. Repeating does not make it more certain.
    - review: required if any part required it, or if the parts disagree about the space.
    - space: the one most parts chose, then the first by name. ``other`` only if nobody chose
      anything else. It counts as new only while no part knew it as an existing space.
    - evidence and tags: all of them, without repeats, sorted.
    """
    groups: dict[str, list[CandidateDraft]] = {}
    for candidate in candidates:
        groups.setdefault(candidate.dedup_key, []).append(candidate)
    return tuple(_merge(groups[key]) for key in sorted(groups))


def is_thin(question: str, memory: CandidateDraft) -> bool:
    """True when the originals should be opened to answer this question.

    A short memory is enough only if its claim or tags hold every topic word of the question and
    its subject or value adds at least one word, which can be the answer. The predicate only names
    the relation: "visits dentist" does not say who the dentist is. A question without any topic
    word always opens. Words must match exactly and the small-word list is English, so the rule
    errs on the side of opening: that costs some tokens, while a missed detail costs the answer.
    """
    asked = set(words(question)) - _SMALL_WORDS
    claimed = set(words(claim_text(memory))) - _SMALL_WORDS
    tagged = {word for tag in memory.tags for word in words(tag)}
    added = set(words(f"{memory.subject} {memory.value}")) - _SMALL_WORDS - asked
    return not asked or not asked <= claimed | tagged or not added
