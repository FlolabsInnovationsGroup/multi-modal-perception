"""Search and merge (guide p10): every query runs both searches on every planned index, through
the port, all at once; then all the lists become one by rank.

Scope filters live inside the port. Nothing here filters by scope afterwards; rows are only
checked for shape, because what a store returns is data. Each search is cut to the time left. A
failed embedding leaves the keyword search running alone (fallback "embed"). An index that is down
or too slow is skipped (fallback "index_unavailable:<index>"). A search that already ran with at
least as many rows is not run again. The ids, codes and quoted texts of the question are also searched for
by themselves: a store ranks by how many words match, so among many rows that share the other words the
one row with the code would come last, behind the rows that are asked for.

The merge is reciprocal rank fusion: a hit scores the sum of weight / (k + rank) over the lists
that hold it, and keeps the trail of where it was found. Ties are broken by index and id, never
by which search answered first.
"""
from __future__ import annotations

import asyncio
import math
from dataclasses import dataclass, field
from typing import Any, Collection, Mapping, Optional, Sequence

from .. import textutil
from ..contracts import (
    INDEXES, OMIT_REASONS, SENSITIVITIES, WAYS, AccessScope, ChatRef, EmbedFailed, Hit, MemoryPlan, MemoryPort,
    SearchResult, Trail, parse_data_class,
)
from ..settings import RetrievalSettings
from .budget import within
from .match import says

FALLBACK_EMBED = "embed"
FALLBACK_INDEX = "index_unavailable:"
STRICTEST = SENSITIVITIES[-1]          # an unreadable sensitivity is treated as private_only
NEUTRAL_WEIGHT = 1.0
FIRST_RANK = 1                         # contracts.Trail: 1 = best in that list
FIRST_VERSION = 1                      # contracts.Hit: the version of a row that names none
MIN_ROWS = 1                           # a search asks for at least one row
MIN_QUERIES = 1                        # the question as typed is always searched
TYPED = 1                              # the number of the question as typed among the queries of a plan
PHRASES = 0                            # the number of the search for only its exact phrases
EXACT, PIECE = "exact", "piece"        # Candidate.asked

SearchKey = tuple[str, str, str, tuple[str, ...]]


@dataclass(frozen=True)
class RankedList:
    """What one search of one index returned, best first."""
    index: str
    query: str                         # the query as planned
    way: str
    hits: tuple[Hit, ...]
    round: int = 1
    number: int = TYPED                # which query of its plan it is, for the log, which holds no text
    full: bool = False                 # as many rows as were asked for: there may be more


@dataclass
class Candidate:
    """One distinct row after the merge."""
    hit: Hit                           # with the trail of every list that held it
    rrf: float = 0.0
    similarity: float = 0.0            # its best score in a search by meaning, 0..1
    asked: str = ""                    # why the question asks for this very row, if it does: EXACT, it holds an id, a code
    #                                    or a quoted text of the question; PIECE, it belongs to the file the question is about

    @property
    def key(self) -> tuple[str, str]:
        return self.hit.key


@dataclass
class SearchOutcome:
    lists: list[RankedList] = field(default_factory=list)
    fallbacks: list[str] = field(default_factory=list)
    omitted: dict[str, dict[str, int]] = field(default_factory=dict)   # per index, the highest count per reason
    ran: int = 0                       # searches that answered
    skipped: int = 0                   # searches that had already run
    failed: int = 0


@dataclass(frozen=True)
class _Search:
    index: str
    query: str
    way: str
    text: str                          # what the port is given
    spaces: Optional[tuple[str, ...]]
    k: int
    number: int

    @property
    def key(self) -> SearchKey:
        return (self.index, self.way, self.text.lower(), self.spaces or ())


def _texts(queries: Sequence[str], cfg: RetrievalSettings) -> list[tuple[int, str, str, str]]:
    """What every planned index is searched for, as (number of the query, query, way, text for the port): each query by
    meaning and by keywords, and the exact phrases of the question by themselves."""
    texts = [(n, query, way, textutil.keyword_query(query, cfg.stopwords) if way == "keyword" else " ".join(query.split()))
             for n, query in enumerate(queries, TYPED) for way in WAYS]
    return texts + [(PHRASES, typed, "keyword", " or ".join(f'"{phrase}"' for phrase in textutil.exact_phrases(typed)))
                    for typed in queries[:1]]


def _searches(plan: MemoryPlan, cfg: RetrievalSettings) -> list[_Search]:
    """Every search the plan asks for, once each, in a fixed order."""
    k = max(min(plan.k, cfg.k_per_search), MIN_ROWS)
    spaces = tuple(plan.spaces)
    texts = _texts(plan.queries[:max(cfg.max_queries, MIN_QUERIES)], cfg)
    found: dict[SearchKey, _Search] = {}
    for index in (i for i in INDEXES if i in plan.indexes):
        for number, query, way, text in texts:
            one = _Search(index, query, way, text, spaces if index == "memories" else None, k, number)
            if text:
                found.setdefault(one.key, one)
    return list(found.values())


def _clean(hit: Any, index: str) -> Optional[Hit]:
    """A row as the rest of the pipeline may rely on it, or None when it is not a row of this index.
    A label that cannot be read becomes the strictest one."""
    if not isinstance(hit, Hit) or hit.index != index or not isinstance(hit.id, str):
        return None
    refs = hit.evidence_refs if isinstance(hit.evidence_refs, (list, tuple)) else ()
    return Hit(index=index, id=hit.id, text=hit.text if isinstance(hit.text, str) else "", score=_number(hit.score),
               version=hit.version if isinstance(hit.version, int) else FIRST_VERSION,
               data_class=parse_data_class(hit.data_class),
               sensitivity=hit.sensitivity if hit.sensitivity in SENSITIVITIES else STRICTEST,
               evidence_refs=tuple(r for r in refs if isinstance(r, str)),
               meta=dict(hit.meta) if isinstance(hit.meta, dict) else {})


def _number(score: Any) -> float:
    """A score as a finite number. Anything else, NaN included, is 0."""
    if isinstance(score, bool) or not isinstance(score, (int, float)) or not math.isfinite(score):
        return 0.0
    return float(score)


def _unit(score: Any) -> float:
    """A similarity as a number from 0 to 1."""
    return min(max(_number(score), 0.0), 1.0)


def _rows(result: Any, one: _Search) -> tuple[Hit, ...]:
    """At most k distinct rows of the asked index, in the order the port gave them."""
    if not isinstance(result, SearchResult):
        raise TypeError("the port did not return a SearchResult")
    rows: dict[str, Hit] = {}
    for raw in result.hits:
        hit = _clean(raw, one.index)
        if hit is not None:
            rows.setdefault(hit.id, hit)
    return tuple(rows.values())[:one.k]


def cite_of(hit: Hit) -> str:
    """"file > heading" for knowledge and the file's name for a document, so an answer can cite it."""
    if hit.index == "knowledge":
        fields: tuple[Any, ...] = (hit.meta.get("file_path"), hit.meta.get("heading_path"))
    elif hit.index == "documents":
        fields = (hit.meta.get("name"),)
    else:
        return ""
    flat = [piece for f in fields for piece in (f if isinstance(f, (list, tuple)) else [f])]
    return " > ".join(" ".join(piece.split()) for piece in flat if isinstance(piece, str) and piece.strip())


def passage_of(hit: Hit) -> str:
    """A row as a reranker or a rule judges it: with the file and heading it stands under. "Send it two
    weeks ahead" says nothing on its own; under "leave-policy.md > How to ask" it is the answer."""
    cite = cite_of(hit)
    return f"{cite}: {hit.text}" if cite else hit.text


def highest(into: dict[str, dict[str, int]], index: str, counts: Any) -> None:
    """Keep the highest count per reason for an index. The port gives counts and never ids, so the
    same row left out by six searches must not count six times: a lower bound, never a sum."""
    if not isinstance(counts, Mapping):
        return
    for reason, n in counts.items():
        if reason in OMIT_REASONS and isinstance(n, int) and not isinstance(n, bool) and n > 0:
            mine = into.setdefault(index, {})
            mine[reason] = max(mine.get(reason, 0), n)


async def _one(one: _Search, scope: AccessScope, memory: MemoryPort, chat: Optional[ChatRef],
               timeout_s: float) -> tuple[Optional[tuple[Hit, ...]], Any, Optional[str]]:
    """One search: its rows, what the port left out, and the name of the fallback if it failed."""
    try:
        result = await within(lambda: memory.search(
            one.index, one.text, one.way, scope, spaces=list(one.spaces) if one.spaces is not None else None,
            chat=chat, k=one.k), timeout_s)
        return _rows(result, one), result.omitted, None
    except EmbedFailed:
        return None, None, FALLBACK_EMBED if one.way == "meaning" else FALLBACK_INDEX + one.index
    except Exception:                     # down, too slow, or an answer that is not a result
        return None, None, FALLBACK_INDEX + one.index


async def run(plan: MemoryPlan, scope: AccessScope, *, memory: MemoryPort, chat: Optional[ChatRef],
              cfg: RetrievalSettings, already_run: dict[SearchKey, int], timeout_s: float,
              round_no: int = 1) -> SearchOutcome:
    """Run the plan's searches side by side. `already_run` maps a search to the rows it was last
    asked for; it is updated with the searches that answered, so a failed one may be tried again."""
    planned = _searches(plan, cfg)
    fresh = [one for one in planned if already_run.get(one.key, 0) < one.k]
    outcome = SearchOutcome(skipped=len(planned) - len(fresh))
    answers = await asyncio.gather(*(_one(one, scope, memory, chat, timeout_s) for one in fresh))
    for one, (rows, omitted, fallback) in zip(fresh, answers):
        if rows is None:
            outcome.failed += 1
            if fallback not in outcome.fallbacks:
                outcome.fallbacks.append(fallback)
            continue
        already_run[one.key] = one.k
        outcome.ran += 1
        outcome.lists.append(RankedList(one.index, one.query, one.way, rows, round_no, one.number, len(rows) >= one.k))
        highest(outcome.omitted, one.index, omitted)
    return outcome


def rrf(lists: Sequence[RankedList], k: int, weights: Optional[Mapping[str, float]] = None) -> list[Candidate]:
    """One list from all lists, best first: sum of weight / (k + rank)."""
    weights = weights or {}
    merged: dict[tuple[str, str], Candidate] = {}
    for ranked in lists:
        weight = weights.get(ranked.way, NEUTRAL_WEIGHT)
        for rank, hit in enumerate(ranked.hits, FIRST_RANK):
            candidate = merged.get(hit.key)
            if candidate is None:
                candidate = merged[hit.key] = Candidate(Hit(
                    index=hit.index, id=hit.id, text=hit.text, score=hit.score, version=hit.version,
                    data_class=hit.data_class, sensitivity=hit.sensitivity, evidence_refs=hit.evidence_refs,
                    meta=dict(hit.meta)))
            candidate.rrf += weight / (k + rank)
            candidate.hit.trail.append(Trail(ranked.index, ranked.query, ranked.way, rank))
            if ranked.way == "meaning":
                candidate.similarity = max(candidate.similarity, _unit(hit.score))
    return sorted(merged.values(), key=lambda c: (-c.rrf, INDEXES.index(c.hit.index), c.hit.id))


# --- what the merged rows are to the question ---------------------------------------------------------

def is_piece(row: Any, files: Collection[str]) -> bool:
    """The row, a hit or an item, is a piece of one of these files."""
    document = row.meta.get("document_id")
    return row.index == "documents" and isinstance(document, str) and document in files


def why_asked(hit: Hit, phrases: Collection[str], files: Collection[str]) -> str:
    """Candidate.asked, for the exact phrases of the question (as words, see `says`) and the files it is about."""
    if is_piece(hit, files):
        return PIECE
    return EXACT if phrases and says(passage_of(hit), phrases) else ""


def asked_first(merged: Sequence[Candidate], most: int) -> list[Candidate]:
    """The merge order, but what the question asks for outright comes first, so that no cut can lose it: at most `most`
    rows with an exact phrase of it, then the pieces of its file in reading order."""
    def place(piece: Candidate) -> tuple[str, float]:
        chunk = piece.hit.meta.get("chunk")
        return piece.hit.meta["document_id"], math.inf if chunk is None else _number(chunk)

    exact = [candidate for candidate in merged if candidate.asked == EXACT][:max(most, 0)]
    first = {candidate.key for candidate in exact}
    return [*exact, *sorted((c for c in merged if c.asked == PIECE), key=place),
            *(c for c in merged if c.asked != PIECE and c.key not in first)]


def cut_off(lists: Sequence[RankedList], scored: Collection[tuple[str, str]], fits: Collection[tuple[str, str]],
            left_out: Collection[tuple[str, str]]) -> bool:
    """Did a search end, or the scoring of its rows, among rows that fit the question? Then more of them may follow.
    That a search came back full says nothing by itself, because one by meaning always does: the last of its rows
    that was scored has to fit. Rows that this model may not receive (`left_out`) are reported elsewhere."""
    for ranked in lists:
        rows = [hit.key for hit in ranked.hits if hit.key not in left_out]
        judged = [key for key in rows if key in scored]
        if judged and judged[-1] in fits and (ranked.full or judged[-1] != rows[-1]):
            return True
    return False


def found_by(lists: Sequence[RankedList], keys: Sequence[tuple[str, str]]) -> list[list[tuple[int, int, str, str, int]]]:
    """For each of these rows the searches that found it, as RetrievalLog.found_by holds them."""
    where: dict[tuple[str, str], list[tuple[int, int, str, str, int]]] = {key: [] for key in keys}
    for ranked in lists:
        for rank, hit in enumerate(ranked.hits, FIRST_RANK):
            if hit.key in where:
                where[hit.key].append((ranked.round, ranked.number, ranked.index, ranked.way, rank))
    return [where[key] for key in keys]
