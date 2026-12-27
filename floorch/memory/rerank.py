"""The reranker (guide p11): one model call scores the merged candidates against the question as
typed.

At most the top 40 go in, each text cut to about 300 tokens, in one call with its own time limit. The
call takes the same model path as the answer, so on a small window fewer go in: only what fits.
The answer is a list of [number, score] pairs and is checked pair by pair: a number that names no
passage and a score that is not a number from 0 to 1 are dropped, NaN and Infinity make the whole
answer invalid, a number given twice keeps its lowest score, and a passage that got a bad score
anywhere in the answer has none, so a passage cannot talk its own score up. A passage left
without a valid score is not ranked in this round; it has no score yet, so a later round asks
again. If too few passages were answered for, or the call failed, the merge order is kept (fallback
"rerank") and the score becomes a rule: the better of the hit's best similarity by meaning and
its word overlap with a part of the question.

The caller has already taken out everything this model path may not receive. Passages are data.
"""
from __future__ import annotations

import json
import math
from dataclasses import dataclass
from typing import Any, Optional, Sequence

from .. import prompts, textutil
from ..contracts import CallResult, Router
from ..settings import RetrievalSettings
from .budget import cut_to_tokens, tokens_of
from .router import answer_of, control_call
from .search import FIRST_RANK, Candidate, passage_of

FALLBACK_RERANK = "rerank"
BY_MODEL = "model"
BY_RULE = "rule"
PAIR = 2                               # an entry of the answer is [number, score]
LOWEST, HIGHEST = 0.0, 1.0             # the range of a score (prompts.RERANK_SYSTEM)


@dataclass
class Scored:
    candidate: Candidate
    score: float                       # 0..1
    by: str                            # model | rule

    @property
    def key(self) -> tuple[str, str]:
        return self.candidate.key


def rule_score(candidate: Candidate, parts: Sequence[str], cfg: RetrievalSettings) -> float:
    """The score without a model: the hit's best similarity by meaning, or its word overlap with a
    part of the question, whichever is better."""
    text = passage_of(candidate.hit)
    overlap = max((textutil.overlap(part, text, cfg.stopwords) for part in parts), default=LOWEST)
    return max(candidate.similarity, overlap)


def _passage_number(value: Any, count: int) -> Optional[int]:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return int(value) if value == int(value) and FIRST_RANK <= value < FIRST_RANK + count else None


def _score(value: Any) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return float(value) if LOWEST <= value <= HIGHEST else None


def read_scores(answer: Optional[dict], count: int) -> tuple[dict[int, float], set[int]]:
    """The valid scores of an answer by passage number, and the passages it gave a bad score. Only
    what checks out is kept: a passage with one bad score has no score at all, however often it is
    named again."""
    raw = answer.get("scores") if answer else None
    scores: dict[int, float] = {}
    bad: set[int] = set()
    for entry in raw if isinstance(raw, list) else []:
        if not isinstance(entry, (list, tuple)) or len(entry) != PAIR:
            continue
        n, score = _passage_number(entry[0], count), _score(entry[1])
        if n is not None and score is None:
            bad.add(n)
        elif n is not None:
            scores[n] = min(score, scores.get(n, score))
    return {n: score for n, score in scores.items() if n not in bad}, bad


def _passages(question: str, top: Sequence[Candidate], window: Optional[int], cfg: RetrievalSettings) -> list[str]:
    """The texts to score, best candidate first, each cut, as many as the window holds beside the rules,
    the question and the answer."""
    room = math.inf if window is None else (
        window - cfg.rerank_max_tokens - tokens_of(prompts.RERANK_SYSTEM) - tokens_of(question))
    passages: list[str] = []
    for candidate in top:
        text = cut_to_tokens(passage_of(candidate.hit), cfg.rerank_text_tokens)
        room -= tokens_of(json.dumps(text, ensure_ascii=False)) + cfg.item_overhead_tokens
        if room < 0:
            break
        passages.append(text)
    return passages


async def order(question: str, candidates: Sequence[Candidate], *, router: Optional[Router], cfg: RetrievalSettings,
                timeout_s: float, window: Optional[int] = None,
                ) -> tuple[list[Scored], Optional[CallResult], Optional[str]]:
    """Score the top candidates against the question. Returns the scored ones best first, the model
    call if one was made, and "rerank" when the rule had to stand in (then the merge order is kept).
    The two kinds of score are never mixed in one answer."""
    top = list(candidates)[:max(cfg.rerank_top, 0)]
    if not top:
        return [], None, None
    parts = textutil.asked_parts(question, cfg.stopwords, cfg.request_cues, cfg.answer_wishes)
    by_rule = [Scored(c, rule_score(c, parts, cfg), BY_RULE) for c in top]
    passages = _passages(question, top, window, cfg)
    if router is None or not passages:
        return by_rule, None, FALLBACK_RERANK
    call = await control_call(router, prompts.rerank_messages(question, passages), max_tokens=cfg.rerank_max_tokens,
                              timeout_s=min(cfg.rerank_timeout_s, timeout_s), cfg=cfg)
    scores, bad = read_scores(answer_of(call), len(passages))
    answered = len(scores) + len(bad)
    if not answered or answered < cfg.rerank_min_coverage * len(passages):
        return by_rule, call, FALLBACK_RERANK
    by_model = [Scored(c, scores[n], BY_MODEL) for n, c in enumerate(top, FIRST_RANK) if n in scores]
    return sorted(by_model, key=lambda s: -s.score), call, None
