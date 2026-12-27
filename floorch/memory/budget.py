"""The two budgets of one context request: tokens and time.

Tokens (guide p11, BUDGET). The ceiling is the smallest of the model's window minus the answer
room, the fixed prompt and the question; the cap of the user's plan; and the caller's ceiling.
The website chat also keeps one fixed cap. It is a limit, not a target. `fit` then keeps the
ranked items that are relevant and still fit, and `covered` says which parts of the question
the kept items answer, which is the rule behind "enough".

Time (guide p8). One deadline holds for the whole call. `within` cuts a single port or model
call to the time left, and makes no call at all when none is left, so a store or a model that
never answers cannot hold a request.

Everything here is a rule: no model, no port, no number of its own.
"""
from __future__ import annotations

import asyncio
import math
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Mapping, Optional, Sequence, TypeVar

from .. import textutil
from ..contracts import AccessScope, ContextItem, ModelInfo
from ..pool import estimate_tokens
from ..settings import RetrievalSettings

T = TypeVar("T")

LIMITS = ("model", "plan", "caller", "website")     # also the order that breaks a tie
MS_PER_S = 1000.0


# --- tokens -----------------------------------------------------------------------------------

@dataclass(frozen=True)
class TokenBudget:
    """The ceiling of one request and the limit that set it."""
    tokens: int
    limited_by: str                                   # model | plan | caller | website
    limits: Mapping[str, int] = field(default_factory=dict)    # every limit that applied


def tokens_of(text: Any) -> int:
    """The estimate FloOrch uses everywhere, so a package and a prompt are counted the same way."""
    return estimate_tokens(text) if isinstance(text, str) else 0


def cut_to_tokens(text: str, limit: int) -> str:
    """The start of the text, at most `limit` tokens by `tokens_of`."""
    total = tokens_of(text)
    if limit <= 0 or not total:
        return ""
    if total <= limit:
        return text
    cut = text[:len(text) * limit // total]
    while cut and tokens_of(cut) > limit:
        cut = cut[:-1]
    return cut


def _whole(value: Any) -> int:
    """A limit as a whole number of tokens. Anything unreadable gives no room at all."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return 0
    return int(value)


def window_of(model: ModelInfo, cfg: RetrievalSettings) -> int:
    """The window of the model path in tokens, or the default one when it is unknown."""
    window = _whole(model.context_window)
    return window if window > 0 else cfg.default_context_window


def answer_tokens(model: ModelInfo, cfg: RetrievalSettings, cap: int) -> int:
    """How long an answer on this model path may be: the share of the window that the context leaves free,
    or `cap` if that is less."""
    return max(min(cap, int(window_of(model, cfg) * cfg.answer_room)), 1)


def _plan_cap(plan_id: Optional[str], cfg: RetrievalSettings) -> Optional[int]:
    """The cap of the user's plan. A plan with no cap on record gets the smallest one."""
    if plan_id is None or not cfg.plan_caps:
        return None
    known = cfg.plan_caps.get(plan_id) if isinstance(plan_id, str) else None
    return _whole(min(cfg.plan_caps.values()) if known is None else known)


def ceiling(model: ModelInfo, scope: AccessScope, ceiling_tokens: Optional[int] = None, *,
            plan_id: Optional[str] = None, fixed_prompt_tokens: Optional[int] = None, question_tokens: int = 0,
            cfg: RetrievalSettings) -> TokenBudget:
    """The token ceiling for history, the file list, the items and any opened original together."""
    window = window_of(model, cfg)
    fixed = cfg.fixed_prompt_tokens if fixed_prompt_tokens is None else max(_whole(fixed_prompt_tokens), 0)
    limits = {"model": window - int(window * cfg.answer_room) - fixed - max(_whole(question_tokens), 0)}
    cap = _plan_cap(plan_id, cfg)
    if cap is not None:
        limits["plan"] = cap
    if ceiling_tokens is not None:
        limits["caller"] = _whole(ceiling_tokens)
    if scope.reader == "website":
        limits["website"] = cfg.website_cap_tokens
    limited_by = min(limits, key=lambda name: (limits[name], LIMITS.index(name)))
    return TokenBudget(max(limits[limited_by], 0), limited_by, limits)


# --- fit and "enough" -------------------------------------------------------------------------

@dataclass
class Fit:
    kept: list[ContextItem]                # in rank order
    over_budget: list[ContextItem]         # relevant, but there was no room left
    tokens: int


def holds(part: str, item: ContextItem, cfg: RetrievalSettings) -> bool:
    """The item, with the file and heading it stands under, holds enough of the part's content words."""
    return textutil.overlap(part, f"{item.cite} {item.text}", cfg.stopwords) >= cfg.cover_min_overlap


def _query_parts(query: str, parts: Sequence[str], cfg: RetrievalSettings) -> set[int]:
    """The part a query was written for. A query that also holds a word that only another part has, as
    the typed question does and most rewordings of it, belongs to no single part."""
    if len(parts) <= 1:
        return set(range(len(parts)))
    said = set(textutil.content_stems(query, cfg.stopwords))
    own = [set(textutil.content_stems(part, cfg.stopwords)) for part in parts]
    return {n for n, part in enumerate(parts) if textutil.overlap(part, query, cfg.stopwords) >= cfg.cover_min_overlap
            and not said & (set().union(*(words for m, words in enumerate(own) if m != n)) - own[n])}


def covered(parts: Sequence[str], items: Sequence[ContextItem], *, cfg: RetrievalSettings) -> list[bool]:
    """For each part of the question: does a kept item cover it? An item covers a part when it holds
    half of its content words, or scores high and was found by that part's own query."""
    found_for: list[set[int]] = []
    for item in items:
        strong = item.score >= cfg.enough_top_score
        found_for.append({n for t in item.trail for n in _query_parts(t.query, parts, cfg)} if strong else set())
    return [any(holds(part, item, cfg) or n in found_for[i] for i, item in enumerate(items))
            for n, part in enumerate(parts)]


def enough(covered_parts: Sequence[bool], items: Sequence[ContextItem], *, cfg: RetrievalSettings) -> bool:
    """The rule the guide starts with (p11): the top score, and every part of the question covered."""
    top = max((item.score for item in items), default=0.0)
    return bool(covered_parts) and all(covered_parts) and top >= cfg.enough_top_score


def _best_for_parts(parts: Sequence[str], items: Sequence[ContextItem], cfg: RetrievalSettings) -> set[tuple[str, str]]:
    """The best-ranked item for each part: it stays even when its score is far below the top one."""
    best: set[tuple[str, str]] = set()
    for part in parts:
        first = next((item for item in items if holds(part, item, cfg)), None)
        if first is not None:
            best.add(first.key)
    return best


def fit(ranked: Sequence[ContextItem], room: int, parts: Sequence[str], *, cfg: RetrievalSettings) -> Fit:
    """Keep, in rank order, what is relevant and still fits. An item below the floors is simply not
    relevant and is not reported. One that does not fit is counted, and a smaller one may still go in."""
    relevant = [item for item in ranked if item.score >= cfg.score_floor]
    top = max((item.score for item in relevant), default=0.0)
    best = _best_for_parts(parts, relevant, cfg)
    kept: list[ContextItem] = []
    over: list[ContextItem] = []
    left = max(room, 0)
    for item in relevant:
        if item.score < cfg.relative_floor * top and item.key not in best:
            continue
        if item.tokens <= left:
            kept.append(item)
            left -= item.tokens
        else:
            over.append(item)
    return Fit(kept, over, sum(item.tokens for item in kept))


# --- time -------------------------------------------------------------------------------------

class Deadline:
    """One point in time for a whole call, read from the caller's clock."""

    def __init__(self, clock: Callable[[], float], seconds: Optional[float]) -> None:
        self.clock = clock
        self.end = math.inf if seconds is None else clock() + seconds

    def left(self) -> float:
        return self.end - self.clock()


async def within(call: Callable[[], Awaitable[T]], timeout_s: float) -> T:
    """Await one port or model call, cut to the time left. With no time left the call is never
    made, so nothing is left half-started. Raises TimeoutError."""
    if timeout_s <= 0:
        raise asyncio.TimeoutError()
    return await asyncio.wait_for(call(), None if math.isinf(timeout_s) else timeout_s)
