"""Picks who answers a message: a buddy, several buddies, or general chat (baseline 11.3).

The order is fixed: the website and the room bot stay in general chat, because a buddy answers
under one user's rights and a room would see it. Then a correction by the user wins, then a pinned
buddy, then the match between the message and each usable buddy's intent examples. A buddy that is called by
its name takes the part that calls it.

A message is cut into its parts by rule, and each part goes to the buddy that fits it. What no buddy
takes is left to general chat, so nothing gets lost. A follow-up that says too little to be matched
("and for A-09?", or the reply to a question a buddy asked) goes back to the buddies that wrote the
last answer. Where the rules are in doubt, general chat gets the part as well.

One cheap model call confirms when two buddies score close, when parts go different ways, or when the
rules are in doubt. It says who takes which part and nothing else: it can never add a buddy or a step,
and no word of the message can get lost or be made up on the way. When its answer cannot be used, the
rules' own choice stands.

A follow-up names what it follows on from in the message before (contracts.Quote). Whether a reader may have
that is not decided here: the runner does it for each reader by itself. A buddy that gets the question only
(Class C) is never given what the user told beside its question.

The module also holds the small helpers every Super-Agent call goes through: `emit` (an event that cannot
break the call) and `ask_model` (one model call through FloRouter that never raises). Decisions, events and
notes hold ids, scores and codes, never message text.
"""
from __future__ import annotations

import inspect
import math
import re
from dataclasses import dataclass, field, replace
from typing import Any, Callable, Iterable, Mapping, Optional, Sequence

from .. import prompts
from ..contracts import (
    BUDDY_CLASSES, D0, D3, GENERAL, SPACES, UNLABELLED, BuddyManifest, BuddyOffer, BuddyPort, CallResult, ComposeStep, Embedder,
    Intent, MemoryPort, Quote, RequestState, Requirement, RouteDecision, Router, Session, ToolSpec, buddy_scope, keep_local,
    parse_data_class,
)
from ..memory.history import before_message, clean_turns
from ..plan import PlanError, extract_json
from ..settings import DEFAULTS, RetrievalSettings, Settings, SuperAgentSettings
from ..textutil import (
    MIN_PART_CONTENT_WORDS, QUESTION_MARKS, QUESTION_WORDS, REQUEST_WORDS, WORD_RE, about_the_answer, asked_parts, asks, clauses,
    content_stems, cosine, exact_phrases, is_code, is_small_talk, loose_ends, only_tells, overlap, points_back, says_little,
    says_nothing_new, split_parts, start_and_end, words,
)
from ..timing import within

__all__ = ["GENERAL", "BUDDY_READERS", "REGISTRY_DOWN", "ROUTE_ERROR", "emit", "within", "ask_model", "time_cut", "read_offers",
           "usable", "route", "correct", "question_for"]

BUDDY_READERS = ("main_chat",)         # a room or the website never reaches a buddy (11.3)
MINIMAL = "minimal"                    # context_policy: the question only (baseline 4.1)
MINIMAL_CLASS = "C"                    # the class that never gets more than that, whatever its manifest says (3)
CALLED_RE = r"@{name}\b|^\W*(?:(?:hey|hi|hello|dear)\s+)?{name}\s*[,:]|\b(?:ask|tell)\s+(?:the\s+)?{name}(?=\s*(?:$|[,:.?!]|\s(?:about|for|if|whether|to|what|who|how|when|where|why)\b))"
CARRIED_ID_RE = re.compile(r"[^\W\d_]{1,6}[-_]\d{1,6}[^\W\d_]?")      # "A-17", "INV-2031"
# Small talk that ends a matter: after a buddy's question "ok" is a reply, "thanks" and "forget it" are not.
ENDS_IT = frozenset({"thanks", "thank", "thx", "ty", "cheers", "bye", "goodbye", "never", "nvm", "forget"})
TIMED_OUT = "TIMEOUT"                  # CallResult.error of a model call that was cut: a code, never raw text
REGISTRY_DOWN = "registry_unavailable"  # RouteDecision.note: nobody could say which buddies there are
ROUTE_ERROR = "route_error"            # RouteDecision.note: placing the message broke, so general chat took it

OnEvent = Optional[Callable[[str, dict], Any]]


# --- helpers shared by the whole package --------------------------------------------------------

def emit(on_event: OnEvent, name: str, data: dict[str, Any]) -> None:
    """Send one event. A listener that fails, or that is a coroutine function, never breaks the call."""
    if on_event is None:
        return
    try:
        pending = on_event(name, data)
        if inspect.iscoroutine(pending):
            pending.close()
    except Exception:  # noqa: BLE001 - an event is never worth losing the answer for
        pass


def time_cut(state: RequestState, cap_s: float, keep_s: float = 0.0) -> float:
    """A limit for one step, cut to what the request has left. `keep_s` is what the steps after it still
    need: it is kept back, but never more than half of what is left."""
    left = state.time_left()
    return cap_s if left is None else max(min(cap_s, left - min(keep_s, left / 2)), 0.0)


async def ask_model(router: Optional[Router], messages: list[dict], *, mode: str, task_type: Optional[str],
                    difficulty: Optional[str], max_tokens: int,
                    timeout_s: float) -> tuple[Optional[CallResult], Optional[str]]:
    """One model call through FloRouter, cut to its time. Returns the call and, when its answer
    cannot be used, a code from ERROR_CODES. Never raises and never keeps the raw error."""
    if router is None:
        return None, "UNAVAILABLE"
    try:
        call = await within(lambda: router.chat(messages, mode=mode, task_type=task_type, difficulty=difficulty,
                                                max_tokens=max_tokens), timeout_s)
    except TimeoutError:
        return CallResult(text="", error=TIMED_OUT), "TIMEOUT"
    except Exception:  # noqa: BLE001 - whatever the router raised, the user gets a plain code
        return None, "UNAVAILABLE"
    if not isinstance(call, CallResult) or not isinstance(call.text, str):
        return None, "UPSTREAM_INVALID"
    return call, None if call.ok else "UNAVAILABLE"


def is_id(value: Any) -> bool:
    """Does this look like a buddy id: one word, no spaces? A correction comes from outside, and
    whatever is not an id must not become a decision or a line in the route log."""
    return isinstance(value, str) and WORD_RE.fullmatch(value) is not None


# --- who may use a buddy --------------------------------------------------------------------------

def _kinds(value: Any, kind: type) -> tuple[Any, ...]:
    return tuple(v for v in value if isinstance(v, kind)) if isinstance(value, (list, tuple)) else ()


def _text(value: Any, otherwise: str = "") -> str:
    return value if isinstance(value, str) and value.strip() else otherwise


def _read(offer: Any) -> Optional[BuddyOffer]:
    """An offer that everything after this can rely on, or None when it is none. What the Registry hands over is
    data too: a line left empty in a manifest arrives as None. Whatever cannot be read counts as not said, and
    what is not said opens nothing."""
    if not isinstance(offer, BuddyOffer) or not isinstance(offer.manifest, BuddyManifest) or not _text(offer.manifest.id):
        return None
    m, spaces, ceiling = offer.manifest, offer.granted_spaces, offer.ceiling
    manifest = replace(
        m, name=_text(m.name, m.id), summary=_text(m.summary), system_prompt=_text(m.system_prompt), audiences=_kinds(m.audiences, str),
        roles=m.roles if isinstance(m.roles, Mapping) else {}, sources=_text(m.sources, "none"),
        intents=tuple(replace(i, examples=_kinds(i.examples, str)) for i in _kinds(m.intents, Intent)),
        tools=_kinds(m.tools, ToolSpec), requires=_kinds(m.requires, Requirement), memory_read=_kinds(m.memory_read, str))
    return replace(
        offer, manifest=manifest, user_roles=_kinds(offer.user_roles, str),
        granted_spaces=None if spaces is None else tuple(s for s in _kinds(spaces, str) if s in SPACES),
        ceiling=ceiling if isinstance(ceiling, int) and not isinstance(ceiling, bool) and D0 <= ceiling <= D3 else D0)


def read_offers(listed: Any) -> tuple[dict[str, BuddyOffer], int]:
    """The Registry's offers by buddy id, in id order, and how many rows could not be read. Each one is read by
    itself, so that a broken one costs nobody else."""
    rows = list(listed) if isinstance(listed, (list, tuple)) else []
    read = [offer for offer in map(_read, rows) if offer is not None]
    offers: dict[str, BuddyOffer] = {}
    for offer in sorted(read, key=lambda o: o.manifest.id):
        offers.setdefault(offer.manifest.id, offer)
    return offers, len(rows) - len(read)


def usable(offer: BuddyOffer, session: Session) -> bool:
    """May this user open this buddy now? Default deny: nothing listed means no (baseline 4.8).

    Class A: the user's platform role is in the manifest's audiences. Class B and C: the user holds
    one of the buddy's own roles."""
    if not isinstance(offer, BuddyOffer) or not isinstance(offer.manifest, BuddyManifest) or offer.enabled is not True:
        return False
    manifest = offer.manifest
    if manifest.klass not in BUDDY_CLASSES:
        return False
    if manifest.klass == "A":
        return session.platform_role in tuple(manifest.audiences or ())
    return any(role in (manifest.roles or {}) for role in tuple(offer.user_roles or ()))


# --- the decision ------------------------------------------------------------------------------------

@dataclass
class _Part:
    """One part of the message, and who may take it."""
    text: str
    row: dict[str, float] = field(default_factory=dict)        # how well each usable buddy fits it
    in_doubt: bool = False             # general chat gets it too, unless the confirm call says otherwise
    background: bool = False           # it looks as if it only tells something: the confirm call may leave it out
    called: tuple[str, ...] = ()       # the buddies it calls by their names: the clearest wish there is
    follows: tuple[str, ...] = ()      # a follow-up: the buddies that wrote the last answer
    with_lead: bool = False            # ... or, when this is set, those of the part before it in the same message
    may_follow: tuple[str, ...] = ()   # it could be one: they get it when the confirm call says so
    given_to: Optional[str] = None     # the buddy that fits the message as a whole, for the part that fits it best

    def owners(self, threshold: float) -> tuple[str, ...]:
        """The buddy that fits it best, if it clears the threshold; ties go to the lower id."""
        if self.called or self.follows or self.given_to or not self.row:
            return self.called or self.follows or ((self.given_to,) if self.given_to else ())
        best = min(self.row, key=lambda buddy: (-self.row[buddy], buddy))
        return (best,) if self.row[best] >= threshold else ()


@dataclass(frozen=True)
class _Before:
    """What the last answer in this chat leaves to a follow-up."""
    buddies: tuple[str, ...] = ()      # who had a part in it
    alone: Optional[str] = None        # the one that had all of it, and gets both turns back
    question: str = ""                 # the message it answered
    question_class: int = UNLABELLED   # and its class
    question_id: str = ""              # and the turn it stands in
    asked: tuple[_Part, ...] = ()      # the parts of that message
    asks_back: bool = False            # it was a question to the user
    unsure: bool = False               # ... but general chat may have asked it, not a buddy
    showable: bool = False             # the model path may see that message
    named: Optional[Quote] = None      # the ids that the user named last ("A-17")


@dataclass(frozen=True)
class _Share:
    """What one buddy gets of a message: the ask, and the parts of the message it covers."""
    buddy: str
    ask: str
    parts: tuple[str, ...]


@dataclass
class _Case:
    """Everything one routing decision needs, so that the steps below take one argument."""
    message: str
    session: Session
    state: RequestState
    offers: dict[str, BuddyOffer]
    router: Optional[Router]
    embedder: Optional[Embedder]
    memory: Optional[MemoryPort]
    settings: Settings
    decision: RouteDecision
    calls: list[CallResult]
    parts: list[_Part] = field(default_factory=list)
    before: _Before = field(default_factory=_Before)
    best: dict[str, float] = field(default_factory=dict)       # a buddy's best match with the message or a part
    notes: list[str] = field(default_factory=list)

    @property
    def cfg(self) -> SuperAgentSettings:
        return self.settings.superagent

    def owners(self) -> dict[str, list[_Part]]:
        """Buddy id -> the parts it may take, in the order they were written."""
        found: dict[str, list[_Part]] = {}
        for part in self.parts:
            for buddy in part.owners(self.cfg.route_threshold):
                found.setdefault(buddy, []).append(part)
        return found


async def route(message: str, session: Session, state: RequestState, *, buddies: Optional[BuddyPort],
                router: Optional[Router], embedder: Optional[Embedder], settings: Optional[Settings] = None,
                correction: Optional[str] = None, memory: Optional[MemoryPort] = None,
                on_event: OnEvent = None) -> tuple[RouteDecision, dict[str, BuddyOffer], list[CallResult]]:
    """Decide who answers. Returns the decision, the Registry's offers by buddy id (usable or not:
    a pinned buddy that is not usable is still the decision, and running it fails plainly) and the
    model calls made. `memory` gives the last turns, which are read only for a message that may be a
    follow-up. Never raises: when anything here breaks, general chat answers."""
    settings = settings or DEFAULTS
    decision = RouteDecision(request_id=state.request_id)
    offers: dict[str, BuddyOffer] = {}
    calls: list[CallResult] = []
    if session.reader not in BUDDY_READERS:
        decision.note = f"reader:{session.reader}"
    elif buddies is None:
        decision.note = "no_registry"
    else:
        try:
            listed = await _offers(buddies, session, state, settings.superagent)
            offers, unread = listed if listed is not None else ({}, 0)
            case = _Case(message if isinstance(message, str) else "", session, state, offers, keep_local(router, session.model),
                         embedder, memory, settings, decision, calls, notes=[f"offers_unread:{unread}"] if unread else [])
            await _decide(case, correction)
            if listed is None:
                decision.note = REGISTRY_DOWN
        except Exception:  # noqa: BLE001 - routing never blocks the answer: general chat takes it, and says so
            decision = RouteDecision(request_id=state.request_id, note=ROUTE_ERROR)
    await _record(decision, buddies, state, settings.superagent)
    emit(on_event, "route", decision.to_dict())
    return decision, offers, calls


async def correct(decision: RouteDecision, to_buddy: Optional[str], *, buddies: Optional[BuddyPort],
                  settings: Optional[Settings] = None) -> RouteDecision:
    """The user corrects a routing decision (baseline 11.3): the same row, now naming their choice.
    `to_buddy` is a buddy id, or None or GENERAL for general chat; anything that is not an id counts
    as general chat. The new decision is returned and the row is updated; a failure to write it
    changes nothing for the user."""
    chosen = to_buddy if is_id(to_buddy) and to_buddy != GENERAL else None
    fixed = replace(decision, chosen=chosen, method="corrected", corrected=True, steps=[], rest="", ask="", follows=(),
                    question_only=(), not_asked=(), suggestion=None,
                    candidates=list(decision.candidates), note=f"was:{decision.method}")
    cfg = (settings or DEFAULTS).superagent
    if buddies is not None:
        try:
            await within(lambda: buddies.record_route(fixed.without_text()), cfg.lookup_timeout_s)
        except Exception:  # noqa: BLE001 - the log never blocks the user's choice
            fixed.note += ";route_not_recorded"
    return fixed


async def _offers(buddies: BuddyPort, session: Session, state: RequestState,
                  cfg: SuperAgentSettings) -> Optional[tuple[dict[str, BuddyOffer], int]]:
    """What `read_offers` makes of the Registry's answer; None when it could not be reached."""
    try:
        return read_offers(await within(lambda: buddies.offers(session), time_cut(state, cfg.lookup_timeout_s)))
    except Exception:  # noqa: BLE001 - no Registry, no buddies: general chat still answers, and says so
        return None


async def _decide(case: _Case, correction: Optional[str]) -> None:
    """Fill in the decision. The order is the rule: correction, pinned, intent."""
    decision, cfg, rules = case.decision, case.cfg, case.settings.retrieval
    if is_id(correction):
        decision.method, decision.corrected = "corrected", True
        decision.chosen = None if correction == GENERAL else correction
        if _question_only(case, correction):       # the message was written to FloBrain, not to this buddy
            case.parts = _cut(case)
            _whole_ask(case, correction)
        return
    if case.session.pinned_buddy:
        decision.method, decision.chosen = "pinned", case.session.pinned_buddy
        return
    examples = {buddy: _examples(offer) for buddy, offer in case.offers.items() if usable(offer, case.session)}
    if not examples or not words(case.message):
        decision.note = ";".join([*case.notes, "empty_message" if examples else "no_buddies"])
        return

    case.parts = _cut(case)
    case.before = await _last_answer(case)
    if case.before.asks_back and any(buddy in examples for buddy in case.before.buddies):
        _set_reply_apart(case)
    await _score(case, examples)
    _place_follow_ups(case)
    _doubt_what_the_memory_knows(case)
    ranked = sorted(case.best.items(), key=lambda pair: (-pair[1], pair[0]))
    decision.candidates, decision.score = ranked, ranked[0][1]
    if len(case.parts) > 1 and ranked[0][1] >= cfg.route_threshold and not case.owners():
        # The message fits a buddy as a whole and no part of it does: the buddy gets the part that fits it best,
        # so that the others are seen to be left over.
        max(case.parts, key=lambda part: part.row.get(ranked[0][0], 0.0)).given_to = ranked[0][0]
    owners = case.owners()
    max_steps = min(case.state.hops_left, cfg.max_buddy_hops)
    candidates = tuple(dict.fromkeys(buddy for part in case.parts for buddy in part.may_follow))
    if max_steps <= 0:
        case.notes.append("no_hops_left")
    elif len(owners) > 1 and max_steps > 1 or owners and (
            any(part.in_doubt for part in case.parts) or _rest(case, [[p.text for p in own] for own in owners.values()])):
        await _decide_composed(case, owners, max_steps)
    elif not owners and candidates and case.router is not None:
        shares, said_rest = await _confirm(case, {}, candidates[:cfg.confirm_candidates], min(max_steps, len(candidates)))
        if shares:
            _apply(case, shares, said_rest)
    elif ranked[0][1] < cfg.route_threshold:
        case.notes.append("below_threshold")
        if ranked[0][1] >= cfg.suggest_threshold:
            decision.suggestion = ranked[0][0]
    else:
        await _decide_single(case, ranked, max_steps)
    decision.note = ";".join(case.notes)


def _cut(case: _Case) -> list[_Part]:
    """The parts of the message that plainly ask, then the sentences beside them that may ask or only tell something."""
    message, rules = case.message, case.settings.retrieval
    parts = [_Part(text) for text in split_parts(message, rules.stopwords, rules.request_cues)]
    return parts + [_Part(text, in_doubt=True, background=only_tells(text) or says_nothing_new(text, rules.stopwords))
                    for text in loose_ends(message, rules.stopwords, rules.request_cues)
                    if not is_small_talk(text, rules.small_talk, rules.stopwords)]


async def _decide_single(case: _Case, ranked: list[tuple[str, float]], max_steps: int) -> None:
    """One buddy clears the threshold and gets the whole message. If others score within the margin, one
    confirm call picks among those; it may also give the message to several of them."""
    top_id, top = ranked[0]
    close = [buddy for buddy, score in ranked[:case.cfg.confirm_candidates] if top - score < case.cfg.route_close_margin]
    case.decision.method, case.decision.chosen = "intent", top_id
    _whole_ask(case, top_id)
    if len(close) > 1:
        shares, _ = await _confirm(case, {}, close, min(max_steps, len(close)))
        if shares is not None and len(shares) == 1:            # picked, not split: it gets everything
            shares = [replace(shares[0], parts=tuple(p.text for p in case.parts))]
        if shares is not None:
            _apply(case, shares)


async def _decide_composed(case: _Case, owners: dict[str, list[_Part]], max_steps: int) -> None:
    """Parts of the message match different buddies, or only some of them match a buddy: one step per
    buddy, in the order of the parts, never more steps than hops are left. One confirm call may move or
    drop steps. What no step covers is left to general chat (`rest`)."""
    ranked = sorted(owners, key=lambda buddy: (-case.best[buddy], buddy))
    kept = [buddy for buddy in owners if buddy in ranked[:case.cfg.confirm_candidates]][:max_steps]
    shown = list(dict.fromkeys([*ranked, *_as_good(case)]))[:case.cfg.confirm_candidates]
    shares = said_rest = None
    if any(part.in_doubt or not part.called and not part.follows for part in case.parts):       # else there is nothing to ask
        shares, said_rest = await _confirm(case, {b: [p.text for p in own] for b, own in owners.items()}, shown, len(kept))
    by_rule = shares is None
    if not by_rule:
        shares = _with_sure_parts(case, shares, max_steps)
    else:
        shares = [_Share(buddy, _stands_alone(case, buddy, " ".join(p.text for p in owners[buddy])),
                         tuple(p.text for p in owners[buddy])) for buddy in kept]
    _apply(case, shares, said_rest)
    if by_rule and case.decision.method == "confirmed":
        case.decision.method = "intent"
    if len(owners) > len(kept):                  # more buddies fit than one request may use
        asked = {share.buddy for share in shares}
        case.decision.not_asked = tuple(buddy for buddy in owners if buddy not in asked)
        case.notes.append(f"steps_cut:{len(owners) - len(kept)}")


def _with_sure_parts(case: _Case, shares: list[_Share], max_steps: int) -> list[_Share]:
    """A sure follow-up, the reply to a buddy's question and a part that calls a buddy by its name stay with that
    buddy: the confirm call may place everything else, but not take that away. "And why?" stays with the part before
    it, wherever that went."""
    for before, part in zip([None, *case.parts], case.parts):
        sure = part.called or (() if part.in_doubt else part.follows)
        if part.with_lead and not part.called:
            sure = tuple(share.buddy for share in shares if sure and before.text in share.parts)
        for buddy in sure:
            n = next((n for n, share in enumerate(shares) if share.buddy == buddy), None)
            if n is None and len(shares) < max_steps:
                shares = [*shares, _Share(buddy, _stands_alone(case, buddy, part.text), (part.text,))]
            elif n is not None and part.text not in shares[n].parts:
                mine = shares[n]
                shares[n] = replace(mine, ask=f"{mine.ask} {part.text}", parts=(*mine.parts, part.text))
    return shares


def _as_good(case: _Case) -> list[str]:
    """The buddies that fit a part as well as the one that owns it: the confirm call may pick them too."""
    threshold, margin = case.cfg.route_threshold, case.cfg.route_close_margin
    return [buddy for part in case.parts if not part.called and not part.follows and part.owners(threshold)
            for buddy, score in sorted(part.row.items()) if score >= threshold and max(part.row.values()) - score < margin]


def _apply(case: _Case, shares: list[_Share], said_rest: Optional[str] = None) -> None:
    """Turn the shares into the decision. One buddy that leaves nothing over gets the whole message."""
    decision = case.decision
    decision.steps, decision.rest, decision.ask, decision.follows, decision.question_only = [], "", "", (), ()
    if not shares:
        decision.method, decision.chosen = "general", None
        return
    rest = _rest(case, [share.parts for share in shares], said_rest)
    decision.chosen, decision.score = shares[0].buddy, case.best[shares[0].buddy]
    if len(shares) == 1 and not rest:
        decision.method = "confirmed"
        _whole_ask(case, shares[0].buddy)
        return
    decision.method, decision.rest = "composed", rest
    decision.steps = [ComposeStep(f"s{n}", share.buddy, _with_background(case, share), _follows(case, share.buddy, share))
                      for n, share in enumerate(shares, 1)]


def _rest(case: _Case, taken: Iterable[Sequence[str]], said_rest: Optional[str] = None) -> str:
    """What is left for general chat: every part that nobody took, and every part in doubt. None may get
    lost without a word, so only this is left out: a wish about the form of the answer ("... and keep it
    short"), and, when the confirm call did not leave it to general chat (`said_rest`), a part in doubt
    that a buddy takes or that only tells something. Without that call nobody can say so."""
    rules, gone = case.settings.retrieval, {text for own in taken for text in own}
    left = []
    for part in case.parts:
        if part.in_doubt:
            keep = said_rest is None or not part.background and part.text not in gone or (
                overlap(part.text, said_rest, rules.stopwords) >= case.cfg.ask_min_overlap)
        else:
            fits = bool(part.owners(case.cfg.route_threshold))
            keep = part.text not in gone and (fits or not about_the_answer(part.text, rules.answer_wishes))
        if keep:
            left.append(part.text)
    return "; ".join(left)             # still readable as separate parts by whoever answers them


# --- the confirm call ----------------------------------------------------------------------------------

async def _confirm(case: _Case, by_rule: Mapping[str, Sequence[str]], candidates: Sequence[str],
                   max_steps: int) -> tuple[Optional[list[_Share]], Optional[str]]:
    """The one cheap confirm call. Returns the validated shares ([] = no buddy fits), or None when the
    answer cannot be used, and what it leaves to general chat. The notes say what became of it."""
    cfg = case.cfg
    if case.router is None:
        case.notes.append("confirm_off:rule_choice")
        return None, None
    earlier = None
    if case.before.showable and any(part.follows or part.may_follow for part in case.parts):
        earlier = {"message": start_and_end(case.before.question, cfg.confirm_earlier_chars), "answered_by": _answered_by(case)}
    messages = prompts.confirm_messages(case.message, [case.offers[buddy].manifest for buddy in candidates], max_steps,
                                        cfg.confirm_examples, earlier)
    call, code = await ask_model(case.router, messages, mode=cfg.control_mode, task_type=cfg.control_task_type,
                                 difficulty=cfg.control_difficulty, max_tokens=cfg.confirm_max_tokens,
                                 timeout_s=time_cut(case.state, cfg.confirm_timeout_s))
    if call is not None:
        case.calls.append(call)
    shares, said_rest = (None, None) if code else _read_confirm(case, call.text, by_rule, candidates, max_steps)
    if shares is None:
        case.notes.append("confirm_failed:rule_choice")
    elif not shares:
        case.notes.append("confirm:none_fits")
    return shares, said_rest


def _answered_by(case: _Case) -> dict[str, str]:
    """Who answered which part of the message before, as far as the rules can tell."""
    before, found = case.before, {name: [] for name in case.before.buddies}
    for part in before.asked:
        for name in (before.alone,) if before.alone else part.owners(case.cfg.route_threshold) or (GENERAL,):
            if name in found:
                found[name].append(part.text)
    return {name: start_and_end(" ".join(texts), case.cfg.confirm_earlier_chars) for name, texts in found.items()}


def _read_confirm(case: _Case, text: str, by_rule: Mapping[str, Sequence[str]], candidates: Sequence[str],
                  max_steps: int) -> tuple[Optional[list[_Share]], Optional[str]]:
    """Check the confirm call's answer. It is untrusted: only candidates count, one step per buddy, at most
    `max_steps`. [] means it said no buddy fits; None means the answer is unusable."""
    try:
        answer = extract_json(text)
    except PlanError:
        return None, None
    raw, said_rest = answer.get("steps"), answer.get("rest")
    if not isinstance(raw, list):
        return None, None
    said_rest = said_rest if isinstance(said_rest, str) else None
    asks = [item["ask"] for item in raw if isinstance(item, dict) and isinstance(item.get("ask"), str)]
    shares: list[_Share] = []
    for item in raw:
        buddy = item.get("buddy") if isinstance(item, dict) else None
        if len(shares) >= max_steps:
            break
        if not isinstance(buddy, str) or buddy not in candidates or any(s.buddy == buddy for s in shares):
            continue
        shares.append(_share(case, buddy, item.get("ask"), by_rule.get(buddy), [*asks, said_rest or ""]))
    if raw and not shares:
        return None, None
    return shares, said_rest


def _share(case: _Case, buddy: str, raw: Any, by_rule: Optional[Sequence[str]], answer: Sequence[str]) -> _Share:
    """Which parts of the message an ask takes, and in whose words it is sent. A part goes where the
    `answer` (all asks, and what is left to general chat) holds it best. The model's wording counts
    only when it holds every word that carries meaning in those parts, and none that the user did not
    write: it may make an ask stand alone, never drop or add anything. Otherwise the parts go as typed, as they
    always do to a buddy that gets the question only: a wording could bring in what stood beside it."""
    stop, texts = case.settings.retrieval.stopwords, [part.text for part in case.parts]
    ask = " ".join(raw.split()) if isinstance(raw, str) else ""
    held = {text: overlap(text, ask, stop) for text in texts}
    covers = [text for text in texts if held[text] >= max(case.cfg.ask_min_overlap, *(overlap(text, a, stop) for a in answer))]
    if not covers:                     # a fragment belongs to the part it fits best; an ask from nowhere to none
        covers = [max(texts, key=lambda text: held[text])] if any(held.values()) else list(by_rule or texts)
    if _question_only(case, buddy):
        may_have = _questions(case, buddy)
        covers = [text for text in covers if text in may_have] or [max(may_have, key=lambda text: held[text])]
        return _Share(buddy, " ".join(covers), tuple(covers))
    typed = " ".join(covers)
    said, written = set(content_stems(ask, stop)), set(content_stems(case.message, stop))
    also_asks = QUESTION_WORDS.intersection(words(typed)[1:])          # "... And why?"
    usable_ask = (set(content_stems(typed, stop)) <= said <= written and also_asks.issubset(words(ask))
                  and len(words(ask)) <= len(words(case.message)))
    return _Share(buddy, _stands_alone(case, buddy, ask if usable_ask else typed), tuple(covers))


def question_only(manifest: BuddyManifest) -> bool:
    """A Class C buddy gets the question and nothing else (baseline 3, 12). A manifest can ask for less than
    its class gets, never for more."""
    return manifest.klass == MINIMAL_CLASS or manifest.context_policy == MINIMAL


def _question_only(case: _Case, buddy: str) -> bool:
    return buddy in case.offers and question_only(case.offers[buddy].manifest)


def _questions(case: _Case, buddy: str) -> list[str]:
    """What of the message a buddy may be given that gets the question only: the parts that plainly ask, and
    those that fit this buddy. What only tells something, or is in doubt, is not its question."""
    asked = [part.text for part in case.parts if not part.in_doubt or buddy in part.owners(case.cfg.route_threshold)]
    return asked or [max(case.parts, key=lambda part: part.row.get(buddy, 0.0)).text]


def question_for(offer: Optional[BuddyOffer], instruction: str, message: str, settings: Settings) -> str:
    """A subtask's instruction as this buddy may get it. The manager words it from the whole message, so a buddy
    that gets the question only is sent the user's own words instead: the parts of the message that ask, and
    that the instruction is about. "" when there is none; then the buddy cannot be asked."""
    if offer is None or not question_only(offer.manifest):
        return instruction
    rules = settings.retrieval
    held = {part: overlap(part, instruction, rules.stopwords)
            for part in asked_parts(message, rules.stopwords, rules.request_cues, rules.answer_wishes)}
    best = max(held.values(), default=0.0)
    return " ".join(part for part, share in held.items() if best and share >= min(best, settings.superagent.ask_min_overlap))


def _ids(text: str) -> tuple[str, ...]:
    return tuple(phrase for phrase in exact_phrases(text) if CARRIED_ID_RE.fullmatch(phrase))


def _takes_ids(case: _Case, ask: str) -> bool:
    """May an ask be told whom it is about? Not when it names an id itself, or is about the user's own ("my blood test")."""
    return not any(is_code(p) for p in exact_phrases(ask)) and set(words(ask)).isdisjoint(case.settings.retrieval.own_words)


def _stands_alone(case: _Case, buddy: str, ask: str) -> str:
    """A part cut out of a message can lose who or what it is about, so it gets the ids of the other buddies'
    parts. Only ids cross like this ("A-17"), never an amount, a date, a phone number or a quoted text, never one
    from the part that is left to general chat, and nothing for a buddy that gets the question only."""
    if not _takes_ids(case, ask) or _question_only(case, buddy):
        return ask
    named = [i for part in case.parts if part.owners(case.cfg.route_threshold) or part.background for i in _ids(part.text)]
    return f"{ask.rstrip()} ({', '.join(dict.fromkeys(named))})" if named else ask


def _whole_ask(case: _Case, buddy: str) -> None:
    """What a buddy is asked that gets the whole message; "" when that is the message as typed."""
    asked = _questions(case, buddy) if _question_only(case, buddy) else [part.text for part in case.parts]
    if len(asked) < len(case.parts):
        ask, case.decision.question_only = " ".join(asked), (buddy,)
    else:
        ask = _stands_alone(case, buddy, case.message)
    case.decision.ask = "" if ask == case.message else ask
    case.decision.follows = _follows(case, buddy)


def _with_background(case: _Case, share: _Share) -> str:
    """One step's ask, with what the user told beside the questions ("he slept badly"): it may matter to any
    of them, also when general chat gets that sentence too. Not for a buddy that gets the question only."""
    told = [part.text for part in case.parts if part.background and part.text not in share.parts]
    if told and _question_only(case, share.buddy):
        case.decision.question_only += (share.buddy,)
        return share.ask
    return f"{share.ask} (The user also said: {' '.join(told)})" if told else share.ask


# --- follow-ups --------------------------------------------------------------------------------------

def _replies(text: str, rules: RetrievalSettings) -> bool:
    """May this be the reply to a question that a buddy asked? Whatever does not ask may: "A-17, thanks", "the
    second one", "ok". So may a wish that says hardly more than an id: "A-17?", "show me A-17". A mere "thanks" or
    "forget it" ends the matter, and a new question is no reply."""
    said = words(text)
    if is_small_talk(text, rules.small_talk, rules.stopwords):
        return ENDS_IT.isdisjoint(said)
    if not any(asks(piece, rules.request_cues) for piece in (text, *clauses(text, rules.stopwords))):
        return True
    own = [w for w in said if w not in rules.stopwords and w not in rules.small_talk and w not in REQUEST_WORDS and not is_code(w)]
    return QUESTION_WORDS.isdisjoint(said) and any(is_code(w) for w in said) and len(own) <= 1


def _set_reply_apart(case: _Case) -> None:
    """After a buddy's question a message may hold the reply and a new question in one breath: "A-17, and when is
    the camp?", "never mind, when is the camp?". What stands before the first clause that asks becomes a part."""
    rules, parts = case.settings.retrieval, []
    for part in case.parts:
        pieces = clauses(part.text, rules.stopwords)
        first = next((n for n, piece in enumerate(pieces) if asks(piece, rules.request_cues)), 0)
        texts = [", ".join(pieces[:first]), ", ".join(pieces[first:])] if first else [part.text]
        parts += [part] if len(texts) == 1 else [_Part(text) for text in texts]
    case.parts = parts


def _doubt_what_the_memory_knows(case: _Case) -> None:
    """A question about what was agreed or said ("how much budget did we approve?") can share its subject with a
    buddy that has never heard of it. FloBrain's memory may know, so the part is in doubt: the confirm call decides,
    and without it general chat gets the part as well. Not when that buddy reads the memory itself."""
    rules = case.settings.retrieval
    for part in case.parts:
        owners = () if part.called or part.follows or part.in_doubt else part.owners(case.cfg.route_threshold)
        if owners and not set(words(part.text)).isdisjoint(rules.recall_words):
            part.in_doubt = not any(buddy_scope(case.session, case.offers[buddy]).memory_on for buddy in owners)


async def _last_answer(case: _Case) -> _Before:
    """Who wrote the last answer of this chat, and to what. Read only when a part of the message may be a
    follow-up; a chat that cannot be read only means that the message is placed on its own."""
    rules, chat, memory = case.settings.retrieval, case.session.chat, case.memory

    def by_user(turn: Any) -> bool:
        return turn.role != "assistant" and not turn.private

    maybe = any(points_back(p.text, rules.back_words) or says_little(p.text, rules.back_words, rules.stopwords)
                or _replies(p.text, rules) or not asks((clauses(p.text, rules.stopwords) or [p.text])[0], rules.request_cues)
                for p in case.parts)
    if memory is None or chat is None or not maybe:
        return _Before()
    try:
        page = clean_turns(await within(lambda: memory.recent_turns(chat, case.session.scope(), limit=rules.history_page),
                                        time_cut(case.state, case.cfg.lookup_timeout_s)))
        turns = sorted(before_message(page, case.message)[0], key=lambda t: t.seq)
    except Exception:  # noqa: BLE001
        return _Before()
    while len(turns) > 2 and turns[-1].role == "assistant" and is_small_talk(turns[-2].text, rules.small_talk, rules.stopwords):
        turns = turns[:-2]                       # "thanks!" in between changes nothing
    if not turns or turns[-1].role != "assistant":
        return _Before()
    last, earlier = turns[-1], turns[-2::-1]
    older = [t for t in earlier if by_user(t)][1:]          # the ids of the message just answered are read from its parts
    named = next((Quote("", _ids(t.text), t.data_class, t.id) for t in older if _ids(t.text)), None)
    before = _Before(last.buddies or ((last.buddy_id,) if isinstance(last.buddy_id, str) else ()), last.buddy_id,
                     asks_back=last.asks_back is True or last.text.rstrip().endswith(QUESTION_MARKS),
                     unsure=last.asks_back is not True and GENERAL in last.buddies, named=named)
    question = next((t for t in earlier if t.role != "assistant"), None)
    if question is None or not by_user(question):
        return before
    asked = split_parts(question.text, rules.stopwords, rules.request_cues)
    return replace(before, question=question.text, question_class=question.data_class, question_id=question.id,
                   asked=tuple(_Part(text) for text in asked),
                   showable=question.data_class <= parse_data_class(case.session.model.max_data_class))


def _place_follow_ups(case: _Case) -> None:
    """Send the parts that say too little to whoever has what they point at: the buddies of the part before
    them in this message, or else those of the last answer. Only buddies this user may still use. With no
    word of its own, or as the reply to a question, a part is surely a follow-up. With one ("and my rent?",
    "is that high?") it may as well be a new question: then it is in doubt, and a buddy that fits it better
    takes it. With more ("and the trip to Lisbon?") only the confirm call can send it back. It is in doubt as well
    when general chat wrote a part of the last answer and nothing says which part is meant ("and where is it?")."""
    rules, before, threshold = case.settings.retrieval, case.before, case.cfg.route_threshold
    for n, part in enumerate(case.parts):
        ahead = case.parts[n - 1].owners(threshold) if n else ()
        usual = ahead or tuple(buddy for buddy in before.buddies if buddy in part.row)
        taken = bool(part.owners(threshold))
        reply = not ahead and before.asks_back and not taken and _replies(part.text, rules)
        if part.called or not usual or not reply and (part.in_doubt or is_small_talk(part.text, rules.small_talk, rules.stopwords)):
            continue
        shared = not ahead and GENERAL in before.buddies and not any(is_code(w) for w in words(part.text))
        sure = not before.unsure if reply else not shared and says_little(part.text, rules.back_words, rules.stopwords, own=0)
        part.with_lead = bool(ahead)
        if sure or reply or not taken and says_little(part.text, rules.back_words, rules.stopwords):
            part.follows, part.in_doubt, part.background = usual, not sure, False
            if not ahead:                        # with a lead the match of that part decides, for both of them
                case.best.update({buddy: 1.0 if sure else max(case.best[buddy], threshold) for buddy in usual})
        elif not taken and points_back(part.text, rules.back_words) and len(words(part.text)) <= case.cfg.follow_up_max_words:
            part.may_follow = usual
        if not ahead and (part.follows or part.may_follow) and "follow_up" not in case.notes:
            case.notes.append("follow_up")


def _follows(case: _Case, buddy: str, share: Optional[_Share] = None) -> tuple[Quote, ...]:
    """What an ask follows on from. A follow-up means nothing alone: it goes along with the part of the message
    before that this buddy was given. And when it says neither who nor what it is about, with the ids that the user
    named last, but not those of a part that general chat answered. Who may be given that is not decided here: the
    runner does it for the buddy, and again for every buddy that is called for it (runner.worded)."""
    parts = [part for part in case.parts if share is None or part.text in share.parts]
    before, threshold, found = case.before, case.cfg.route_threshold, []
    placed = any(not part.with_lead and buddy in part.follows + part.may_follow for part in parts)
    if placed:
        said = " ".join(p.text for p in before.asked if before.alone == buddy or buddy in p.owners(threshold))
        found += [Quote(said, _ids(said), before.question_class, before.question_id)] if said else []
    if _takes_ids(case, case.message) and (placed or any(points_back(p.text, case.settings.retrieval.back_words) for p in parts)):
        ids = tuple(dict.fromkeys(i for p in before.asked if before.alone or p.owners(threshold) for i in _ids(p.text)))
        named = Quote("", ids, before.question_class, before.question_id) if ids else before.named
        found += [named] if named is not None else []
    return tuple(found)


# --- scoring ---------------------------------------------------------------------------------------

def _examples(offer: BuddyOffer) -> list[str]:
    return [example for intent in offer.manifest.intents for example in intent.examples if example.strip()]


def _called(text: str, manifest: BuddyManifest) -> bool:
    """Is this buddy called by its name: "Ask the Neuro Buddy about A-17", "Finance Buddy, can we ..."? A name of one
    word ("Study") is an everyday word as well, so it counts only where somebody is spoken to: "@study", "Study: ...",
    "ask Study about ..."."""
    said = words(text)
    for name in {tuple(words(manifest.name)), tuple(words(manifest.id))} - {()}:
        if len(name) > 1 and any(tuple(said[n:n + len(name)]) == name for n in range(len(said) - len(name) + 1)):
            return True
        if len(name) == 1 and re.search(CALLED_RE.format(name=re.escape(name[0])), text, re.IGNORECASE):
            return True
    return False


async def _score(case: _Case, examples: dict[str, list[str]]) -> None:
    """Score every buddy against the message, each part and the parts of the message before, by its best
    intent example: by meaning, or by shared words when the embedder is off, fails or answers with
    something unusable. A part that no buddy takes, although one of its clauses fits a buddy well, is cut
    there: meaning finds what the rules for cutting a message did not see, in any language."""
    stop, threshold = case.settings.retrieval.stopwords, case.cfg.route_threshold
    rules, called = case.settings.retrieval, [case.offers[buddy].manifest for buddy in examples]
    pieces = [[] if is_small_talk(part.text, rules.small_talk, stop) else clauses(part.text, stop) for part in case.parts]
    texts = [case.message, *(p.text for p in case.parts), *(p.text for p in case.before.asked), *(c for own in pieces for c in own)]
    flat = [example for buddy in examples for example in examples[buddy]]
    vectors = await _embed(case.embedder, texts + flat, time_cut(case.state, case.cfg.lookup_timeout_s))
    if vectors is None:
        case.notes.append("embed_fallback:words")

    def match(n: int, example_no: int) -> float:
        if vectors is None:
            return _dice(texts[n], flat[example_no], stop)
        return max(cosine(vectors[n], vectors[len(texts) + example_no]), 0.0)

    def row(n: int) -> dict[str, float]:
        scores, first = {}, 0
        for buddy, own in examples.items():
            scores[buddy] = max((match(n, first + i) for i in range(len(own))), default=0.0)
            first += len(own)
        return scores | {m.id: 1.0 for m in called if _called(texts[n], m)}

    rows = iter([row(n) for n in range(len(texts))])
    whole = next(rows)
    for part in (*case.parts, *case.before.asked):
        part.row, part.called = next(rows), tuple(m.id for m in called if _called(part.text, m))
    cut: list[_Part] = []
    for part, own in zip(case.parts, pieces):
        scored = [(text, next(rows)) for text in own]
        cut += _cut_by_meaning(part, scored, threshold, stop)
        if part.owners(threshold) and not part.called:      # a buddy takes all of it, but a clause of it may ask for something else
            cut += [_Part(text, row, in_doubt=True) for text, row in scored if max(row.values()) < threshold
                    and MIN_PART_CONTENT_WORDS <= len(set(content_stems(text, stop))) < len(set(content_stems(part.text, stop)))
                    and not QUESTION_WORDS.isdisjoint(words(text))]
    case.parts = cut
    case.best = {buddy: max([score, *(part.row[buddy] for part in case.parts)]) for buddy, score in whole.items()}


def _cut_by_meaning(part: _Part, pieces: list[tuple[str, dict[str, float]]], threshold: float,
                    stopwords: Sequence[str]) -> list[_Part]:
    """The part itself; or, when no buddy takes it but one or more of its clauses fit a buddy, those
    clauses as parts of their own, with what stands before and after them. One word is no request:
    a clause needs two that carry meaning."""
    def fits(text: str, row: dict[str, float]) -> bool:
        return max(row.values()) >= threshold and len(content_stems(text, stopwords)) >= MIN_PART_CONTENT_WORDS

    if part.owners(threshold) or not any(fits(text, row) for text, row in pieces):
        return [part]
    cut: list[tuple[str, dict[str, float], bool]] = []
    for text, row in pieces:
        hit = fits(text, row)
        if hit or not cut or cut[-1][2]:
            cut.append((text, row if hit else dict.fromkeys(row, 0.0), hit))
        else:
            cut[-1] = (f"{cut[-1][0]}, {text}", cut[-1][1], False)
    return [_Part(text, row, part.in_doubt) for text, row, _ in cut]


async def _embed(embedder: Optional[Embedder], texts: list[str], timeout_s: float) -> Optional[list[Sequence[float]]]:
    """One vector per text, or None when the embedder cannot be used."""
    if embedder is None:
        return None
    try:
        vectors = await within(lambda: embedder.embed(texts), timeout_s)
    except Exception:  # noqa: BLE001 - any embedder failure means: score by words instead
        return None
    if not isinstance(vectors, (list, tuple)) or len(vectors) != len(texts):
        return None
    return list(vectors) if all(_is_vector(v, vectors[0]) for v in vectors) else None


def _is_vector(vector: Any, first: Any) -> bool:
    if not isinstance(vector, (list, tuple)) or not vector or len(vector) != len(first):
        return False
    return all(isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x) for x in vector)


def _dice(text: str, example: str, stopwords: Sequence[str]) -> float:
    """Shared content words of two texts, 0..1 (the Dice measure): the rule-only stand-in for
    similarity by meaning."""
    a, b = set(content_stems(text, stopwords)), set(content_stems(example, stopwords))
    return 2 * len(a & b) / (len(a) + len(b)) if a and b else 0.0


async def _record(decision: RouteDecision, buddies: Optional[BuddyPort], state: RequestState,
                  cfg: SuperAgentSettings) -> None:
    """Write the buddy_route row. A failure to write it never blocks the answer (11.3)."""
    if buddies is None:
        return
    try:
        await within(lambda: buddies.record_route(decision.without_text()), time_cut(state, cfg.lookup_timeout_s))
    except Exception:  # noqa: BLE001
        decision.note = ";".join(n for n in (decision.note, "route_not_recorded") if n)
