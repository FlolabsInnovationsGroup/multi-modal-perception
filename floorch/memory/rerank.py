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
its word overlap with a part of the question. A row that the question asks for outright (it holds the
very code, say) has the highest score by that rule, and has it too when the model passed over it.

When the question has several parts, the same call says which of them no passage answers ("open"). That
is the check behind "enough" which a rule can only guess at by shared words. It counts when every number in
it names a part, and not at all otherwise.

The caller has already taken out everything this model path may not receive. Passages are data, and so are
the last turns of the chat, which go along when the question points back at them ("and where is it?").
"""
from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from typing import Any, Optional, Sequence

from .. import prompts, textutil
from ..contracts import CallResult, Router
from ..settings import RetrievalSettings
from .budget import cut_to_tokens, tokens_of
from .match import Matcher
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


@dataclass
class Ranking:
    """What scoring the candidates gave."""
    scored: list[Scored] = field(default_factory=list)     # by the model, best first; by the rule, in the merge order
    call: Optional[CallResult] = None  # the model call, if one was made
    fallback: Optional[str] = None     # "rerank" when the rule had to stand in for the model
    open_parts: Optional[list[int]] = None       # the parts that no passage answers, counted from 0. None = the model did
    #                                              not say


def rule_score(candidate: Candidate, parts: Sequence[str], match: Matcher) -> float:
    """The score without a model: the hit's best similarity by meaning, or its word overlap with a
    part of the question, whichever is better. The highest for a row that the question asks for outright."""
    if candidate.asked:
        return HIGHEST
    text = passage_of(candidate.hit)
    overlap = max((match.overlap(part, text) for part in parts), default=LOWEST)
    return max(candidate.similarity, overlap)


def _is_number(value: Any) -> bool:
    """A finite number, however long: a model can write four hundred digits."""
    return isinstance(value, (int, float)) and not isinstance(value, bool) and abs(value) < math.inf


def _listed(value: Any, count: int) -> Optional[int]:
    """The number of a passage or a part, when it names one of the `count` that were sent."""
    return int(value) if _is_number(value) and FIRST_RANK <= value < FIRST_RANK + count and value == int(value) else None


def _score(value: Any) -> Optional[float]:
    return float(value) if _is_number(value) and LOWEST <= value <= HIGHEST else None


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
        n, score = _listed(entry[0], count), _score(entry[1])
        if n is not None and score is None:
            bad.add(n)
        elif n is not None:
            scores[n] = min(score, scores.get(n, score))
    return {n: score for n, score in scores.items() if n not in bad}, bad


def read_open(answer: Optional[dict], count: int) -> Optional[list[int]]:
    """The parts that no passage answers, counted from 0. None when the answer does not say it, or when one entry is
    not the number of a part: then nothing in it can be relied on."""
    raw = answer.get("open") if answer else None
    if not count or not isinstance(raw, list):
        return None
    named = {_listed(entry, count) for entry in raw}
    return None if None in named else sorted(n - FIRST_RANK for n in named)


def _passages(top: Sequence[Candidate], room: float, cfg: RetrievalSettings) -> list[str]:
    """The texts to score, best candidate first, each cut, as many as the room holds."""
    passages: list[str] = []
    for candidate in top:
        text = cut_to_tokens(passage_of(candidate.hit), cfg.rerank_text_tokens)
        room -= tokens_of(json.dumps({"n": len(passages) + 1, "text": text}, ensure_ascii=False)) + 1      # and the comma
        if room < 0:
            break
        passages.append(text)
    return passages


async def order(question: str, candidates: Sequence[Candidate], *, router: Optional[Router], match: Matcher,
                timeout_s: float, window: Optional[int] = None, parts: Sequence[str] = (),
                recent: Sequence[str] = ()) -> Ranking:
    """Score the top candidates against the question as typed. `parts` are those of a question with several that
    have no answer yet; `recent` the last turns, as lines, when the question points back at them. Both go to the
    model beside the question and take their room from the passages."""
    cfg = match.cfg
    top = list(candidates)[:max(cfg.rerank_top, 0)]
    if not top:
        return Ranking()
    asked = textutil.asked_parts(question, cfg.stopwords, cfg.request_cues, cfg.answer_wishes)
    by_rule = [Scored(c, rule_score(c, asked, match), BY_RULE) for c in top]
    beside = sum(tokens_of(m["content"]) for m in prompts.rerank_messages(question, [], parts, recent))
    passages = _passages(top, math.inf if window is None else window - cfg.rerank_max_tokens - beside, cfg)
    if router is None or not passages:
        return Ranking(by_rule, None, FALLBACK_RERANK)
    call = await control_call(router, prompts.rerank_messages(question, passages, parts, recent),
                              max_tokens=cfg.rerank_max_tokens, timeout_s=min(cfg.rerank_timeout_s, timeout_s), cfg=cfg)
    answer = answer_of(call)
    scores, bad = read_scores(answer, len(passages))
    answered = len(scores) + len(bad)
    if not answered or answered < cfg.rerank_min_coverage * len(passages):
        return Ranking(by_rule, call, FALLBACK_RERANK)
    by_model = [Scored(c, scores[n], BY_MODEL) for n, c in enumerate(top, FIRST_RANK) if n in scores]
    passed_over = [s for n, s in enumerate(by_rule, FIRST_RANK) if s.candidate.asked and n not in scores and n not in bad]
    return Ranking(sorted(by_model, key=lambda s: -s.score) + passed_over, call, open_parts=read_open(answer, len(parts)))
