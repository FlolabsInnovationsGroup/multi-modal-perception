"""The plan for one search round: which indexes, which memory spaces, which queries, how many rows
(guide p9 and p23, Memory changes p2 to p5).

Rules come first and need no model: what the scope and the chat allow at all. A short or exact
lookup is planned by rule alone. Otherwise one small model call may narrow the plan: it can drop
indexes and spaces and add search texts, and it can do nothing else. Its answer is checked field by
field. Anything it names that was not allowed is ignored, and a broken answer, an error or a
timeout gives the rule plan instead, noted as fallback "plan". It may say that nothing needs looking
up, but not for a question that names something: the user's own things, a number or a quoted text.

When it is in doubt whether anything needs looking up at all, one round is made, in every place that this
chat allows; when it finds nothing the search is over. A later round searches for each part that has no
answer yet by itself, and the model is told what was tried, so that it writes other words.

The question is data. It reaches the model as a JSON value, and nothing the model sends back can
widen the scope, raise a limit or add an index.
"""
from __future__ import annotations

import json
import re
from dataclasses import replace
from typing import Any, Optional, Sequence

from .. import prompts, textutil
from ..contracts import (
    ALWAYS_SEARCHED_SPACES, INDEXES, WAYS, AccessScope, CallResult, ChatRef, FileRef, MemoryPlan, Router, Turn,
)
from ..settings import RetrievalSettings
from .budget import within
from .match import says

FALLBACK_PLAN = "plan"
NEUTRAL_WEIGHT = 1.0                   # every list weighs the same unless the question holds an exact phrase
TYPED_QUERIES = 1                      # the question as typed is always the first query
NOT_SO_SURE = "model_said_nothing"     # MemoryPlan.note: searched by rule although the model saw no need
ASKS_NOTHING = "asks_nothing"          # MemoryPlan.note: a few words that neither ask nor name anything
IN_DOUBT = (NOT_SO_SURE, ASKS_NOTHING) # nothing may need looking up: a round that finds nothing ends the search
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


def whole_files(question: str, chat: Optional[ChatRef], files: Sequence[FileRef], cfg: RetrievalSettings) -> frozenset[str]:
    """The files of this chat that the question is about as a whole: "summarise the attached file", "translate
    lab-guide.pdf". That is not a lookup, because no piece answers it alone. All of them when it names none."""
    if chat is None or not says(question, cfg.whole_text_words):
        return frozenset()
    names = {f.id: " ".join(textutil.words(f.name.rsplit(".", 1)[0])) for f in files if isinstance(f.id, str)}
    named = frozenset(id_ for id_ in chat.attachments if names.get(id_) and says(question, [names[id_]]))
    return named or frozenset(chat.attachments if says(question, cfg.file_words) else ())


def asks_for_all(question: str, cfg: RetrievalSettings) -> bool:
    """"List every invoice", "how many of them are open": an answer from the first few rows would be wrong."""
    return says(question, cfg.all_words)


def weights_for(typed: str, cfg: RetrievalSettings) -> dict[str, float]:
    """Keyword lists weigh more when the question holds an id, a code or quoted text."""
    exact = bool(textutil.exact_phrases(typed))
    return {way: cfg.keyword_weight_exact if exact and way == "keyword" else NEUTRAL_WEIGHT for way in WAYS}


def _rows(typed: str, round_no: int, cfg: RetrievalSettings, *, lookup: bool = False, whole_file: bool = False) -> int:
    """How many rows each search brings back: as many as it may once a first round was not enough, and at once when
    the question asks for all of something or is about a file as a whole."""
    if round_no > 0 or whole_file or asks_for_all(typed, cfg):
        return cfg.k_per_search
    return min(cfg.k_lookup if lookup else cfg.k_default, cfg.k_per_search)


def _rewrite_room(cfg: RetrievalSettings) -> int:
    """How many search texts may follow the typed question in one round."""
    return max(min(cfg.max_queries - TYPED_QUERIES, cfg.max_rewrites), 0)


def _queries(typed: str, missing: Sequence[str], written: Any, cfg: RetrievalSettings) -> list[str]:
    """The typed question first, then each part that has no answer yet by itself, then the usable search texts that the
    model wrote. Never more than the limit."""
    texts = [" ".join(raw.split()) for raw in written if isinstance(raw, str)] if isinstance(written, list) else []
    texts = [text for text in texts if text and len(text) <= cfg.max_query_chars]
    parts = [textutil.start_and_end(" ".join(part.split()), cfg.max_query_chars) for part in missing]
    queries: dict[str, str] = {}
    for text in (typed, *parts, *texts):
        queries.setdefault(" ".join(text.split()).lower(), text)
    return list(queries.values())[:TYPED_QUERIES + _rewrite_room(cfg)]


def _names(raw: Any, known: Sequence[str]) -> list[str]:
    """The known names a model listed, in our own order. Everything else it wrote is dropped."""
    listed = {item.strip().lower() for item in raw if isinstance(item, str)} if isinstance(raw, list) else set()
    return [name for name in known if name in listed]


def _rule_plan(frame: MemoryPlan, missing: Sequence[str], allowed: Sequence[str], granted: Sequence[str], round_no: int,
               cfg: RetrievalSettings) -> MemoryPlan:
    """The plan without a model: every allowed index and space, and no rewrite. History only when the question
    points back, when a first round was not enough, or in doubt, because then this round is the only one."""
    typed = frame.queries[0]
    back = round_no > 0 or frame.note in IN_DOUBT or textutil.refers_to_past(typed, cfg.past_cues)
    indexes = [index for index in allowed if index != "history" or back]
    return replace(frame, indexes=indexes, spaces=list(granted) if "memories" in indexes else [],
                   queries=_queries(typed, missing, None, cfg), needs_history="history" in indexes)


def _model_plan(frame: MemoryPlan, answer: dict, missing: Sequence[str], allowed: Sequence[str], granted: Sequence[str],
                round_no: int, cfg: RetrievalSettings) -> Optional[MemoryPlan]:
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
    return replace(frame, indexes=indexes, spaces=spaces if "memories" in indexes else [], source="model",
                   queries=_queries(frame.queries[0], missing, answer.get("queries"), cfg), needs_history="history" in indexes)


def _names_something(typed: str, cfg: RetrievalSettings) -> bool:
    """Is the question about something only FloBrain can know: the user's or the team's own, an earlier
    turn, a quoted text, a date, an amount or an id?"""
    own = {*cfg.own_words, *cfg.self_words}
    return (any(word in own or any(ch.isdigit() for ch in word) for word in textutil.words(typed))
            or bool(textutil.exact_phrases(typed)) or textutil.asks_when(typed) or textutil.refers_to_past(typed, cfg.past_cues))


def _asks_nothing(typed: str, cfg: RetrievalSettings) -> bool:
    """A few words without a request word or a question mark that name nothing either: "cool cool thx gn". It may
    still be a topic ("vendor review date"), so it is looked up, but only once."""
    return (textutil.is_short_lookup(typed, cfg.short_lookup_words) and not _names_something(typed, cfg)
            and not any(mark in typed for mark in textutil.QUESTION_MARKS)
            and set(textutil.words(typed)).isdisjoint(cfg.request_cues))


def last_words(recent: Sequence[Turn], cfg: RetrievalSettings) -> list[str]:
    """The last turns as short lines: enough to see what "it" means, never a whole pasted text."""
    turns = list(recent)[-cfg.plan_recent_turns:] if cfg.plan_recent_turns > 0 else []
    return [f"{t.role}: {textutil.start_and_end(' '.join(t.text.split()), cfg.plan_turn_chars)}" for t in turns]


async def plan(question: str, scope: AccessScope, chat: Optional[ChatRef], *, missing: Sequence[str] = (),
               tried: Sequence[str] = (), whole_file: bool = False, router: Optional[Router], cfg: RetrievalSettings,
               round_no: int = 0, allowed: Sequence[str], recent: Sequence[Turn] = (), timeout_s: float,
               today: str = "") -> tuple[MemoryPlan, Optional[CallResult], Optional[str]]:
    """The plan for round `round_no` (0 is the first), the model call if one was made, and the name
    of the fallback if the rules had to stand in.

    `question` is the question as typed, which is always the first query. A later round is for the parts of it that
    are still `missing`, and `tried` are the search texts used so far. `whole_file`: it is about a file of the chat as
    a whole. `allowed` comes from `allowed_indexes`; `chat` is not needed beyond that and is taken so the call reads
    like the guide's router.plan(question, scope, chat)."""
    allowed = [index for index in INDEXES if index in allowed]
    granted = list(scope.granted_spaces()) if "memories" in allowed else []
    follows_up = bool(recent) and textutil.points_back(question, cfg.back_words)
    lookup = (round_no == 0 and not follows_up and not whole_file
              and textutil.is_short_lookup(question, cfg.short_lookup_words))
    frame = MemoryPlan(indexes=[], spaces=[], queries=[question], weights=weights_for(question, cfg),
                       k=_rows(question, round_no, cfg, lookup=lookup, whole_file=whole_file),
                       source="lookup" if lookup else "rules", note=ASKS_NOTHING if _asks_nothing(question, cfg) else "")
    if not allowed or not question.strip():
        return replace(frame, source="rules", note="nothing_to_search"), None, None
    if textutil.is_small_talk(question, cfg.small_talk, cfg.stopwords):
        return replace(frame, source="rules", note="small_talk"), None, None
    rules = _rule_plan(frame, missing, allowed, granted, round_no, cfg)
    if lookup:
        return rules, None, None
    if router is None:
        return rules, None, FALLBACK_PLAN
    messages = prompts.plan_messages(" ".join(missing) or question, allowed, granted, _rewrite_room(cfg),
                                     last_words(recent, cfg), today, tried)
    call = await control_call(router, messages, max_tokens=cfg.plan_max_tokens,
                              timeout_s=min(cfg.plan_timeout_s, timeout_s), cfg=cfg)
    answer = answer_of(call)
    planned = _model_plan(frame, answer, missing, allowed, granted, round_no, cfg) if answer is not None else None
    if planned is None:
        return rules, call, FALLBACK_PLAN
    if not planned.indexes and _names_something(question, cfg):
        planned = _rule_plan(replace(frame, note=NOT_SO_SURE), missing, allowed, granted, round_no, cfg)
    if whole_file:                        # the file itself is always looked into, whatever the model says
        planned.indexes = [index for index in allowed if index in planned.indexes or index == "documents"]
    return planned, call, None
