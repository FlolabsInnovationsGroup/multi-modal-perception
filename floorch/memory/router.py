"""The plan for one search round: which indexes, which memory spaces, which queries, how many rows
(guide p9 and p23, Memory changes p2 to p5).

Rules come first and need no model: what the scope and the chat allow at all. A short or exact
lookup is planned by rule alone. Otherwise one small model call may narrow the plan: it can drop
indexes and spaces and add search texts, and it can do nothing else. Its answer is checked field by
field. Anything it names that was not allowed is ignored, and a broken answer, an error or a
timeout gives the rule plan instead, noted as fallback "plan". It may say that nothing needs looking
up, but not for a question that names something: the user's own things, a number or a quoted text.

The question is data. It reaches the model as a JSON value, and nothing the model sends back can
widen the scope, raise a limit or add an index.
"""
from __future__ import annotations

import json
import re
from typing import Any, Optional, Sequence

from .. import prompts, textutil
from ..contracts import ALWAYS_SEARCHED_SPACES, INDEXES, WAYS, AccessScope, CallResult, ChatRef, MemoryPlan, Router, Turn
from ..settings import RetrievalSettings
from .budget import within

FALLBACK_PLAN = "plan"
NEUTRAL_WEIGHT = 1.0                   # every list weighs the same unless the question holds an exact phrase
TYPED_QUERIES = 1                      # the question as typed is always the first query
NOT_SO_SURE = "model_said_nothing"     # MemoryPlan.note: searched by rule although the model saw no need
FENCE_RE = re.compile(r"```(?:json)?")


# --- what a model answered --------------------------------------------------------------------

def _no_constants(name: str) -> Any:
    """json.loads accepts NaN and Infinity. A control answer holding one is not valid."""
    raise ValueError(f"{name} is not valid JSON")


def parse_object(text: Any) -> Optional[dict]:
    """The one JSON object in a model's answer, or None. Code fences and chatter around it are fine."""
    if not isinstance(text, str):
        return None
    text = FENCE_RE.sub("", text)
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        data = json.loads(text[start:end + 1], parse_constant=_no_constants)
    except (ValueError, RecursionError):
        return None
    return data if isinstance(data, dict) else None


async def control_call(router: Router, messages: list[dict], *, max_tokens: int, timeout_s: float,
                       cfg: RetrievalSettings) -> Optional[CallResult]:
    """One small model call through FloRouter, cut to the time left. None when it failed to return."""
    try:
        call = await within(lambda: router.chat(messages, mode=cfg.control_mode, task_type=cfg.control_task_type,
                                                difficulty=cfg.control_difficulty, max_tokens=max_tokens), timeout_s)
    except Exception:                     # the model service is down or too slow: the caller falls back
        return None
    return call if isinstance(call, CallResult) else None


def answer_of(call: Optional[CallResult]) -> Optional[dict]:
    """The JSON object a control call answered with, or None for an error or anything else."""
    return None if call is None or call.error else parse_object(call.text)


# --- rules ------------------------------------------------------------------------------------

def memory_refused(scope: AccessScope) -> bool:
    """A buddy whose manifest reads memory, but whose user has not switched memory on for it."""
    return scope.reader == "buddy" and bool(scope.reads) and not scope.memory_on


def allowed_indexes(scope: AccessScope, chat: Optional[ChatRef], cfg: RetrievalSettings, *,
                    recent_count: Optional[int] = None) -> list[str]:
    """The indexes this reader may search for this chat (the matrix of guide p13). Rules only.

    `recent_count` is how many turns the recent window just loaded: the history index is only worth
    searching when the chat is longer than that."""
    if scope.reader == "website":
        return ["knowledge"]
    loaded = cfg.recent_turns_kept if recent_count is None else recent_count
    allowed = {
        "memories": scope.memory_on,
        "knowledge": True,
        "history": chat is not None and scope.reader != "buddy" and chat.turn_count > loaded,
        "documents": chat is not None and bool(chat.attachments),
    }
    return [index for index in INDEXES if allowed[index]]


def weights_for(typed: str, cfg: RetrievalSettings) -> dict[str, float]:
    """Keyword lists weigh more when the question holds an id, a code or quoted text."""
    exact = bool(textutil.exact_phrases(typed))
    return {way: cfg.keyword_weight_exact if exact and way == "keyword" else NEUTRAL_WEIGHT for way in WAYS}


def _rows(round_no: int, lookup: bool, cfg: RetrievalSettings) -> int:
    if round_no > 0:
        return cfg.k_per_search
    return min(cfg.k_lookup if lookup else cfg.k_default, cfg.k_per_search)


def _rewrite_room(cfg: RetrievalSettings) -> int:
    """How many search texts may follow the typed question in one round."""
    return max(min(cfg.max_queries - TYPED_QUERIES, cfg.max_rewrites), 0)


def _queries(typed: str, more: Any, cfg: RetrievalSettings) -> list[str]:
    """The typed question first, then the usable search texts, never more than the limit."""
    limit = TYPED_QUERIES + _rewrite_room(cfg)
    queries = [typed]
    seen = {" ".join(typed.split()).lower()}
    for raw in more if isinstance(more, list) else []:
        text = " ".join(raw.split()) if isinstance(raw, str) else ""
        if len(queries) >= limit:
            break
        if text and len(text) <= cfg.max_query_chars and text.lower() not in seen:
            seen.add(text.lower())
            queries.append(text)
    return queries


def _names(raw: Any, known: Sequence[str]) -> list[str]:
    """The known names a model listed, in our own order. Everything else it wrote is dropped."""
    listed = {item.strip().lower() for item in raw if isinstance(item, str)} if isinstance(raw, list) else set()
    return [name for name in known if name in listed]


def _rule_plan(typed: str, ask: str, allowed: Sequence[str], granted: Sequence[str], round_no: int,
               cfg: RetrievalSettings, *, lookup: bool = False) -> MemoryPlan:
    """The plan without a model: every allowed index and space, history only when the question
    points back or a first round was not enough, and no rewrite."""
    back = round_no > 0 or textutil.refers_to_past(typed, cfg.past_cues)
    indexes = [index for index in allowed if index != "history" or back]
    return MemoryPlan(indexes=indexes, spaces=list(granted) if "memories" in indexes else [],
                      queries=_queries(typed, [ask], cfg), needs_history="history" in indexes,
                      k=_rows(round_no, lookup, cfg), weights=weights_for(typed, cfg),
                      source="lookup" if lookup else "rules")


def _model_plan(answer: dict, typed: str, allowed: Sequence[str], granted: Sequence[str], round_no: int,
                cfg: RetrievalSettings) -> Optional[MemoryPlan]:
    """The model's answer as a plan, or None when it is not a usable plan. The model only drops."""
    raw_indexes = answer.get("indexes")
    if not isinstance(raw_indexes, list):
        return None
    named = _names(raw_indexes, allowed)
    needs_history = answer.get("needs_history") is True and "history" in allowed
    if round_no > 0:                      # a first round was not enough: search everywhere allowed
        indexes, spaces = list(allowed), list(granted)
    else:
        indexes = [i for i in allowed if (i in named and i != "history") or (i == "history" and needs_history)]
        chosen = _names(answer.get("spaces"), granted)
        spaces = [s for s in granted if s in chosen or s in ALWAYS_SEARCHED_SPACES] if chosen else list(granted)
    if raw_indexes and not indexes:       # it named something, and nothing of it can be searched
        return None
    return MemoryPlan(indexes=indexes, spaces=spaces if "memories" in indexes else [],
                      queries=_queries(typed, answer.get("queries"), cfg), needs_history="history" in indexes,
                      k=_rows(round_no, False, cfg), weights=weights_for(typed, cfg), source="model")


def _names_something(typed: str, cfg: RetrievalSettings) -> bool:
    """Is the question about something only FloBrain can know: the user's or the team's own, an earlier
    turn, a quoted text, a date, an amount or an id?"""
    own = set(cfg.own_words)
    return (any(word in own or any(ch.isdigit() for ch in word) for word in textutil.words(typed))
            or bool(textutil.exact_phrases(typed)) or textutil.asks_when(typed) or textutil.refers_to_past(typed, cfg.past_cues))


def _last_words(recent: Sequence[Turn], cfg: RetrievalSettings) -> list[str]:
    """The last turns as short lines: enough to see what "it" means, never a whole pasted text."""
    turns = list(recent)[-cfg.plan_recent_turns:] if cfg.plan_recent_turns > 0 else []
    return [f"{t.role}: {textutil.start_and_end(' '.join(t.text.split()), cfg.plan_turn_chars)}" for t in turns]


async def plan(question: str, scope: AccessScope, chat: Optional[ChatRef], *, typed: Optional[str] = None,
               router: Optional[Router], cfg: RetrievalSettings, round_no: int = 0, allowed: Sequence[str],
               recent: Sequence[Turn] = (), timeout_s: float) -> tuple[MemoryPlan, Optional[CallResult], Optional[str]]:
    """The plan for round `round_no` (0 is the first), the model call if one was made, and the name
    of the fallback if the rules had to stand in.

    `question` is what this round asks for: the typed question at first, the parts still missing
    later. `typed` is the question as typed, which is always the first query. `allowed` comes from
    `allowed_indexes`; `chat` is not needed beyond that and is taken so the call reads like the
    guide's router.plan(question, scope, chat)."""
    typed = question if typed is None else typed
    allowed = [index for index in INDEXES if index in allowed]
    granted = list(scope.granted_spaces()) if "memories" in allowed else []
    if not allowed or not typed.strip():
        return MemoryPlan(indexes=[], spaces=[], queries=[typed], k=_rows(round_no, False, cfg),
                          weights=weights_for(typed, cfg), source="rules", note="nothing_to_search"), None, None
    if textutil.is_small_talk(typed, cfg.small_talk, cfg.stopwords):
        return MemoryPlan(indexes=[], spaces=[], queries=[typed], k=_rows(round_no, True, cfg),
                          weights=weights_for(typed, cfg), source="rules", note="small_talk"), None, None
    follows_up = bool(recent) and textutil.points_back(typed, cfg.back_words)
    if round_no == 0 and textutil.is_short_lookup(typed, cfg.short_lookup_words) and not follows_up:
        return _rule_plan(typed, typed, allowed, granted, round_no, cfg, lookup=True), None, None
    rules = _rule_plan(typed, question, allowed, granted, round_no, cfg)
    if router is None:
        return rules, None, FALLBACK_PLAN
    messages = prompts.plan_messages(question, allowed, granted, _rewrite_room(cfg), _last_words(recent, cfg))
    call = await control_call(router, messages, max_tokens=cfg.plan_max_tokens,
                              timeout_s=min(cfg.plan_timeout_s, timeout_s), cfg=cfg)
    answer = answer_of(call)
    planned = _model_plan(answer, typed, allowed, granted, round_no, cfg) if answer is not None else None
    if planned is None:
        return rules, call, FALLBACK_PLAN
    if not planned.indexes and _names_something(typed, cfg):
        rules.note = NOT_SO_SURE
        return rules, call, None
    return planned, call, None
