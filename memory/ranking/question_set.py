"""Measure search with one fixed set of questions (memory pack R2).

Every version of the search is run on the same questions and compared in one table. A search is
any async function that takes a ``Question`` and returns a ``SearchRun``.
"""

from __future__ import annotations

import json
import math
import statistics
import time
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass

KINDS = ("exact", "meaning", "multi-part", "old-turn", "file")
INDEXES = ("memories", "knowledge", "history", "documents")
READERS = ("main_chat", "room_bot", "website", "buddy")
_KEYS = {"id", "question", "scope", "expected", "kind"}

Ref = tuple[str, str]  # (index, id of the row, file section, message or chunk)


@dataclass(frozen=True)
class Question:
    id: str
    text: str
    reader: str
    user: str
    expected: frozenset[Ref]
    kind: str


@dataclass(frozen=True)
class SearchRun:
    refs: tuple[Ref, ...]  # best first
    tokens: int = 0
    cost: float = 0.0


@dataclass(frozen=True)
class Report:
    name: str
    questions: int
    recall_at_5: float
    recall_at_10: float
    first_hit_rank: float | None  # average over questions with a right hit
    mean_reciprocal_rank: float  # 1 is always first; a question without a right hit counts 0
    missed: int  # questions without any right hit
    median_ms: float
    p95_ms: float
    tokens: int
    cost: float


def parse_questions(lines: Iterable[str]) -> list[Question]:
    """One JSON object per line. Raises ``ValueError`` with the line number on any problem."""
    questions, seen = [], set()
    for number, line in enumerate(lines, 1):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
            if not isinstance(row, dict) or row.keys() != _KEYS:
                raise ValueError("needs exactly " + ", ".join(sorted(_KEYS)))
            scope = row["scope"]
            question = Question(
                row["id"], row["question"], scope["reader"], scope["user"],
                frozenset((item["index"], item["ref"]) for item in row["expected"]), row["kind"],
            )
            if not all(isinstance(text, str) and text.strip() for text in (question.id, question.text, question.user)):
                raise ValueError("id, question and user must be text")
            if question.id in seen:
                raise ValueError("repeated id")
            if question.kind not in KINDS or question.reader not in READERS:
                raise ValueError("unknown kind or reader")
            if not question.expected or any(index not in INDEXES or not ref for index, ref in question.expected):
                raise ValueError("needs at least one expected answer in a known index")
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError(f"question line {number}: {exc}") from exc
        seen.add(question.id)
        questions.append(question)
    return questions


def _percentile(values: Sequence[float], share: float) -> float:
    return sorted(values)[math.ceil(share * len(values)) - 1]


async def measure(
    name: str,
    search: Callable[[Question], Awaitable[SearchRun]],
    questions: Sequence[Question],
    clock: Callable[[], float] = time.perf_counter,
) -> Report:
    if not questions:
        raise ValueError("no questions")
    recall_5, recall_10, ranks, times = [], [], [], []
    tokens, cost = 0, 0.0
    for question in questions:
        start = clock()
        run = await search(question)
        times.append((clock() - start) * 1000)
        refs = list(dict.fromkeys(run.refs))
        recall_5.append(len(question.expected & set(refs[:5])) / len(question.expected))
        recall_10.append(len(question.expected & set(refs[:10])) / len(question.expected))
        ranks.append(next((rank for rank, ref in enumerate(refs, 1) if ref in question.expected), None))
        tokens += run.tokens
        cost += run.cost
    hits = [rank for rank in ranks if rank]
    return Report(
        name=name,
        questions=len(questions),
        recall_at_5=statistics.fmean(recall_5),
        recall_at_10=statistics.fmean(recall_10),
        first_hit_rank=statistics.fmean(hits) if hits else None,
        mean_reciprocal_rank=sum(1 / rank for rank in hits) / len(questions),
        missed=len(questions) - len(hits),
        median_ms=statistics.median(times),
        p95_ms=_percentile(times, 0.95),
        tokens=tokens,
        cost=cost,
    )


def comparison_table(reports: Sequence[Report]) -> str:
    """Markdown, one row per search."""
    rows = [
        "| Search | Recall@5 | Recall@10 | First hit | MRR | Missed | Median ms | p95 ms | Tokens | Cost |",
        "|---|---|---|---|---|---|---|---|---|---|",
    ]
    for r in reports:
        first = "none" if r.first_hit_rank is None else f"{r.first_hit_rank:.2f}"
        rows.append(
            f"| {r.name} | {r.recall_at_5:.2f} | {r.recall_at_10:.2f} | {first} | {r.mean_reciprocal_rank:.2f} "
            f"| {r.missed} | {r.median_ms:.0f} | {r.p95_ms:.0f} | {r.tokens} | {r.cost:.4f} |"
        )
    return "\n".join(rows)
