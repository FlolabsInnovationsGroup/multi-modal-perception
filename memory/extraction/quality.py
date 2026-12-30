"""Score extraction against labelled records.

The number that matters most is false promotion: how often something the user did not state as
their own fact would be stored as if they had.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass

from memory.extraction.types import CandidateDraft

NOTHING = "none"  # label for text that must not become a memory at all
NOT_THE_USERS_FACT = frozenset({"assistant_suggested", "third_party", "hypothetical", NOTHING})


@dataclass(frozen=True)
class Label:
    record_id: str
    message_id: str
    span_start: int
    span_end: int
    claim_type: str
    space: str


@dataclass(frozen=True)
class Quality:
    labels: int
    drafts: int
    precision: float
    recall: float
    false_promotion_rate: float  # share of "explicit" drafts that are not the user's own fact
    space_accuracy: float  # share of correct drafts filed under the right space

    def summary(self) -> str:
        return (
            f"labels={self.labels} drafts={self.drafts} precision={self.precision:.2f} recall={self.recall:.2f} "
            f"false_promotion={self.false_promotion_rate:.2f} space_accuracy={self.space_accuracy:.2f}"
        )


def _overlap(draft: CandidateDraft, label: Label) -> int:
    return max(
        (
            min(item.span_end, label.span_end) - max(item.span_start, label.span_start)
            for item in draft.evidence
            if (item.record_id, item.message_id) == (label.record_id, label.message_id)
        ),
        default=0,
    )


def _share(part: int, whole: int, empty: float) -> float:
    return part / whole if whole else empty


def evaluate(drafts: Sequence[CandidateDraft], labels: Iterable[Label]) -> Quality:
    """Match each draft to the label its quote overlaps most; each label counts once."""
    labels = list(labels)
    matched: set[int] = set()
    right_space = explicit = promoted = 0
    for draft in drafts:
        best = max(range(len(labels)), key=lambda i: _overlap(draft, labels[i]), default=None)
        label = labels[best] if best is not None and _overlap(draft, labels[best]) > 0 else None
        if draft.claim_type == "explicit":
            explicit += 1
            promoted += label is None or label.claim_type in NOT_THE_USERS_FACT
        if label is not None and label.claim_type != NOTHING and best not in matched:
            matched.add(best)
            right_space += draft.space == label.space
    wanted = sum(label.claim_type != NOTHING for label in labels)
    return Quality(
        labels=wanted,
        drafts=len(drafts),
        precision=_share(len(matched), len(drafts), 1.0),
        recall=_share(len(matched), wanted, 1.0),
        false_promotion_rate=_share(promoted, explicit, 0.0),
        space_accuracy=_share(right_space, len(matched), 1.0),
    )
