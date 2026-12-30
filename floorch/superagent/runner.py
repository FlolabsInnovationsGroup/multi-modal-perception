"""Runs one buddy for the Super-Agent and turns whatever happens into one plain BuddyResult.

A Class A buddy has no service: the Super-Agent runs the buddy's own system prompt, with context
read under the buddy's own scope and with findings from the interfaces its manifest requires
(baseline 11.3, 24.1). A Class B or C buddy is called through the Gateway's `chat` tool (4.2).

What holds for every run:
  - Hops are counted in RequestState, and given out before anything runs side by side, so the
    same request always gives the same hops to the same calls.
  - A buddy never gets a conversation turn, a file or a finding above its ceiling, and no text
    above the model path goes into a prompt. The ceiling and the opt-in come from the Registry's
    offer, never from the manifest and never from a tool result.
  - The same holds for a buddy that is called for another one. An earlier message that an ask follows on
    from is a turn like any other: `worded` decides, for each reader by itself, whether it goes along.
  - Every await on a port or a model is cut to its time limit and to what the request has left.
  - A Gateway error, a timeout, a broken envelope, a wrong type or an unexpected exception each
    become a result with a code from ERROR_CODES and a plain message. The raw error goes nowhere,
    nothing is retried here (the Gateway retries), and no canned answer stands in for the buddy.
  - Text from a tool, a memory or a file is data: it is passed on inside a data block or shown as
    it is, and nothing in it changes who is called, how often, or with which rights.
  - Events and hop rows hold ids, codes, counts and times, never text.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field, replace
from typing import Any, Callable, Iterable, Mapping, Optional, Sequence

from .. import prompts
from ..contracts import (
    D0, D3, ENVELOPE_STATUSES, ERROR_CODES, PURPOSES, AccessScope, BuddyOffer, BuddyManifest, BuddyPort, BuddyResult,
    CallContext, ContextPackage, Envelope, FileRef, GatewayError, HistoryBlock, HopLimitReached,
    HopRecord, InterfaceSpec, MemoryPort, Omitted, Quote, RequestState, Requirement, Router, Session, Turn, buddy_scope,
    all_spaces, context_hash, highest_class, keep_local, pairwise_id, parse_data_class,
)
from ..memory.budget import answer_tokens
from ..memory.history import before_message, clean_turns
from ..settings import DEFAULTS, Settings, SuperAgentSettings
from ..textutil import is_small_talk, refers_to_past, says_little
from ..tokens import estimate_tokens, trim_to_tokens
from .routing import BUDDY_READERS, OnEvent, ask_model, emit, question_only, usable, within

__all__ = ["USER_MESSAGES", "conversation_for", "run_buddy", "worded"]

# What the user is told for each error code (baseline 4.5, 11.2). Safe to show: no code says who
# failed inside, and the raw error text is never used.
USER_MESSAGES: dict[str, str] = {
    "INVALID_INPUT": "The buddy could not use this request as it was sent.",
    "UNSUPPORTED_OPERATION": "The buddy cannot do this.",
    "UNAUTHENTICATED": "Your sign-in could not be checked. Please sign in again.",
    "ACCESS_DENIED": "You do not have access to this buddy.",
    "CONSENT_REQUIRED": "This buddy needs consent before it can use this data.",
    "NOT_FOUND": "The buddy could not find what was asked for.",
    "CONFLICT": "This request conflicts with something already in progress.",
    "RATE_LIMITED": "The buddy is getting too many requests. Please try again in a moment.",
    "QUOTA_EXCEEDED": "The usage limit for this buddy has been reached.",
    "UPSTREAM_INVALID": "The buddy gave an answer that could not be used. Nothing from it is shown.",
    "UNAVAILABLE": "The buddy is not available right now.",
    "NOT_CONFIGURED": "This buddy is not set up for your organisation.",
    "TIMEOUT": "The buddy took too long. You can try again.",
    "INTERNAL_ERROR": "Something went wrong while running the buddy.",
}
assert tuple(USER_MESSAGES) == ERROR_CODES

HOP_LIMIT_MESSAGE = "This request already used as many buddies as one request may use, so this part was left out."
JOB_MESSAGE = "The buddy has started the work. The result will follow when it is done."
NEEDS_INPUT_MESSAGE = "The buddy needs more information from you before it can answer."
MODEL_FAILED_MESSAGE = "{name} could not write an answer right now."
REQUIRED_MISSING_MESSAGE = "{name} cannot answer this: it needs {interface}, which could not be had. {reason}"
CUT_OFF_NOTE = "(This answer was cut off at the length limit.)"
CONTEXT_MISSING = "What FloBrain remembers and knows could not be read for this answer."
TURNS_UNREAD = "The last turns of this chat could not be read, so the buddy did not see them."
QUESTION_ALONE = "This buddy only gets the question itself, not what was said before it."
TURNS_NOT_PASSED = "Some earlier turns of this chat were not passed to the buddy, because it is not cleared for them."
FILES_UNREAD = "The files of this chat could not be read, so the buddy did not get them."
NO_USABLE_ANSWER = "It gave no answer that could be used here."
ABOVE_CEILING = "Its answer holds data that may not be passed on here."
SELF_CALL = "A buddy cannot answer its own request."

CHAT_TOOL = "chat"                     # the one tool every Class B and C buddy must have (4.2)
ANSWER_KIND = "answer"                 # the kind of interface tool the Super-Agent calls (24.2)
USAGE_KEYS = ("model_calls", "input_tokens", "output_tokens", "latency_ms", "cost_usd")
NOTHING = -1                           # below every data class: no earlier message may go to this reader


# --- small pieces ------------------------------------------------------------------------------------

@dataclass
class Window:
    """The time one buddy run may still use: its own 45 s budget, which covers context, findings
    and the model (baseline 8), cut to what the request has left minus what is kept back."""
    state: RequestState
    ends: float                        # a clock() value
    reserve_s: float = 0.0

    @classmethod
    def open(cls, state: RequestState, cfg: SuperAgentSettings, reserve_s: float = 0.0) -> "Window":
        return cls(state, state.clock() + cfg.tool_timeout_s, reserve_s)

    def left(self, cap_s: float, keep_s: float = 0.0) -> float:
        """A limit of `cap_s` seconds, cut to this window. `keep_s` is what the steps after it still need:
        it is kept back, but never more than half of what is left."""
        left = self.ends - self.state.clock()
        request = self.state.time_left()
        if request is not None:
            left = min(left, request - self.reserve_s)
        return max(min(cap_s, left - min(keep_s, left / 2)), 0.0)


@dataclass
class Need:
    """One interface a Class A buddy requires, looked up before any hop is given out."""
    requirement: Requirement
    tool: Optional[str] = None         # the interface's tool of kind "answer"
    provider: Optional[str] = None     # the buddy bound to the interface in this org
    about: str = ""                    # what it gives, in plain words, for the user
    code: Optional[str] = None         # why it cannot be called, from ERROR_CODES
    reason: str = ""                   # the same, as the user is told
    hop: Optional[int] = None
    clearance: int = NOTHING           # the highest class of an earlier message the provider may be given. A provider
    #                                    that is not among this user's offers is not known, so it gets none
    ceiling: int = D3                  # the provider's own ceiling, when it is known

    @property
    def label(self) -> str:
        return self.about or self.requirement.interface

    def refuse(self, code: str, reason: str = "") -> "Need":
        self.code, self.reason = code, reason or USER_MESSAGES[code]
        return self


@dataclass
class _Finding:
    """What one required interface gave."""
    need: Need
    text: str = ""                     # the handoff summary: the only thing that is passed on
    reason: str = ""                   # why there is none, as the user is told
    code: Optional[str] = None
    asks_back: bool = False            # the reason is a question to the user
    quoted: bool = False               # the reason is the provider's own text
    data_class: int = D0
    quoted_class: int = D0             # the class of the earlier message the provider was given with the ask
    sources: list[dict[str, Any]] = field(default_factory=list)
    record: Optional[HopRecord] = None

    @property
    def ok(self) -> bool:
        return bool(self.text)


def failure_code(exc: BaseException) -> str:
    """The code a failure is reported under. The exception's own text is never used."""
    if isinstance(exc, GatewayError):
        return exc.error_code if exc.error_code in ERROR_CODES else "INTERNAL_ERROR"
    if isinstance(exc, TimeoutError):
        return "TIMEOUT"
    if isinstance(exc, HopLimitReached):
        return "RATE_LIMITED"
    return "INTERNAL_ERROR"


def failed(offer: Any, code: str, message: str = "") -> BuddyResult:
    """A buddy that gave nothing: a code and one plain sentence."""
    manifest = offer.manifest if isinstance(offer, BuddyOffer) and isinstance(offer.manifest, BuddyManifest) else None
    return BuddyResult(buddy=manifest.id if manifest else "", name=manifest.name if manifest else "",
                       klass=manifest.klass if manifest else "", status="failed", error_code=code,
                       user_message=message or USER_MESSAGES[code])


def refusal(offer: Any, ask: Any, session: Session) -> Optional[BuddyResult]:
    """Why this buddy cannot be run at all, before a hop is spent on it. None = it can."""
    if not isinstance(offer, BuddyOffer) or not isinstance(offer.manifest, BuddyManifest):
        return failed(offer, "INVALID_INPUT")
    if not isinstance(ask, str) or not ask.strip():
        return failed(offer, "INVALID_INPUT")
    if session.reader not in BUDDY_READERS:
        return failed(offer, "ACCESS_DENIED")
    if offer.enabled is not True:
        return failed(offer, "UNAVAILABLE")
    if not usable(offer, session):
        return failed(offer, "ACCESS_DENIED")
    if offer.manifest.klass != "A" and offer.manifest.tool(CHAT_TOOL) is None:
        return failed(offer, "UNSUPPORTED_OPERATION")
    return None


def call_ceiling(offer: BuddyOffer) -> int:
    """The ceiling a buddy is called under: the one the Registry granted in its offer, never the one
    its manifest asks for. A grant that cannot be read is the lowest class, not the default one."""
    ceiling = offer.ceiling
    return ceiling if isinstance(ceiling, int) and not isinstance(ceiling, bool) and D0 <= ceiling <= D3 else D0


def clearance(offer: BuddyOffer) -> int:
    """The highest class of an earlier message that may be passed on to this buddy."""
    return NOTHING if question_only(offer.manifest) else call_ceiling(offer)


def worded(ask: str, follows: Iterable[Quote], limit: int, returned: Iterable[Turn] = ()) -> tuple[str, int]:
    """The ask as one reader gets it, and the class of what was added to it. A follow-up means little alone, so
    it goes along with what it follows on from: the part of an earlier message, or only the ids that it names.
    This is the one place where an earlier message gets into an ask, and it is a turn like any other: only a
    reader that is cleared for its class (`limit`) gets it. Whoever gets that turn back as its own (`returned`)
    needs no quote."""
    own = {turn.id for turn in returned}
    allowed = [q for q in follows if parse_data_class(q.data_class) <= limit and not (q.turn_id and q.turn_id in own)]
    said = [q.text for q in allowed if q.text]
    named = [i for i in dict.fromkeys(i for q in allowed if not q.text for i in q.ids) if i not in ask and i not in " ".join(said)]
    if said:
        ask = f"{ask.rstrip()} (This follows on from: {' '.join(said)})"
    if named:
        ask = f"{ask.rstrip()} ({', '.join(named)})"
    return ask, max((parse_data_class(q.data_class) for q in allowed if q.text or set(q.ids) & set(named)), default=D0)


def clean_usage(usage: Any) -> dict[str, Any]:
    """The counts of a usage block. Anything that is not a known count is dropped, so that no text
    from a tool can reach a hop row."""
    if not isinstance(usage, dict):
        return {}
    return {key: usage[key] for key in USAGE_KEYS
            if isinstance(usage.get(key), (int, float)) and not isinstance(usage.get(key), bool)}


def envelope_problem(envelope: Any, ceiling: int) -> bool:
    """True when a tool's answer breaks the shape of the result envelope (baseline 4.4) or is
    labelled above the ceiling. Such an answer is unusable as a whole: no partial data."""
    if not isinstance(envelope, Envelope) or envelope.status not in ENVELOPE_STATUSES:
        return True
    label = envelope.data_class
    if label is not None:
        if isinstance(label, bool) or not isinstance(label, int) or not D0 <= label <= D3 or label > ceiling:
            return True
    lists = (envelope.cards, envelope.evidence, envelope.action_proposals)
    if not all(isinstance(rows, list) and all(isinstance(row, dict) for row in rows) for rows in lists):
        return True
    optional_dicts = (envelope.result, envelope.confidence, envelope.job)
    if not all(part is None or isinstance(part, dict) for part in optional_dicts):
        return True
    if not isinstance(envelope.usage, dict):
        return True
    result = envelope.result or {}
    if not all(isinstance(result.get(key, ""), str) for key in ("text", "summary")):
        return True
    if envelope.status == "ok":
        return not envelope.text.strip()
    if envelope.status == "abstained":
        return not isinstance(envelope.abstain_reason, str) or not envelope.abstain_reason.strip()
    if envelope.status == "job":
        return not (envelope.job or {}).get("id")
    return False


# --- the conversation and the files a buddy is given ---------------------------------------------------

@dataclass
class _Talk:
    """The last turns of the chat, as one buddy may be given them."""
    turns: tuple[Turn, ...] = ()       # oldest first
    left_out: int = 0                  # turns it is not cleared for
    never: bool = False                # this buddy gets the question only
    unread: bool = False               # the chat could not be read

    def missing(self, ask: str, settings: Settings) -> list[str]:
        """What to say about it. Turns that were held back matter only to an ask that needs them."""
        if self.unread:
            return [TURNS_UNREAD]
        cfg = settings.retrieval
        needed = says_little(ask, cfg.back_words, cfg.stopwords) or refers_to_past(ask, cfg.past_cues)
        return ([QUESTION_ALONE] if self.never else [TURNS_NOT_PASSED] if self.left_out else []) if needed else []


async def conversation_for(offer: BuddyOffer, session: Session, *, memory: Optional[MemoryPort],
                           settings: Optional[Settings] = None, message: str = "") -> tuple[Turn, ...]:
    """The last turns of the chat that this buddy may be given, oldest first, within
    `conversation_tokens`. A buddy never reads chat history itself: FloBrain passes the turns in
    the call (guide p13). A turn goes along if its class is at or below the buddy's ceiling, where no
    label counts as D2, or if it was written to or by this buddy alone; and only if this buddy may read,
    now, the memory it was written from. A private turn never does, and neither does the `message` that is
    being answered, when the store has it already."""
    settings = settings or DEFAULTS
    return (await _conversation(offer, session, memory, settings, settings.superagent.lookup_timeout_s, message)).turns


async def _conversation(offer: BuddyOffer, session: Session, memory: Optional[MemoryPort], settings: Settings,
                        timeout_s: float, message: str) -> _Talk:
    if memory is None or session.chat is None or question_only(offer.manifest):
        return _Talk(never=session.chat is not None and question_only(offer.manifest))
    try:
        page = clean_turns(await within(lambda: memory.recent_turns(session.chat, session.scope(),
                                                                    limit=settings.retrieval.history_page), timeout_s))
    except Exception:  # noqa: BLE001 - no conversation is a weaker call, not a failed one; it is said
        return _Talk(unread=True)
    page = before_message(page, message)[0]
    scope, ceiling = buddy_scope(session, offer), call_ceiling(offer)
    mine = offer.manifest.id
    service = mine if offer.manifest.klass != "A" else None
    allowed = [t for t in page if (t.buddy_id == mine or t.data_class <= ceiling) and not t.private and _open_to(t, scope, service)]
    kept: list[Turn] = []
    left = settings.superagent.conversation_tokens
    for turn in sorted(allowed, key=lambda t: t.seq, reverse=True):
        if left <= 0:
            break
        text = trim_to_tokens(turn.text, left)
        kept.append(turn if text == turn.text else replace(turn, text=text))
        left -= estimate_tokens(text)
    given, left_out, chatter = {t.id for t in allowed}, 0, False
    for turn in sorted(page, key=lambda t: t.seq):              # a "thanks" and the reply to it are nothing to miss
        if turn.role == "user":
            chatter = is_small_talk(turn.text, settings.retrieval.small_talk, settings.retrieval.stopwords)
        left_out += turn.id not in given and not chatter
    return _Talk(tuple(reversed(kept)), left_out)


def _open_to(turn: Turn, scope: AccessScope, service: Optional[str]) -> bool:
    """May this buddy read the memory that a turn was written from? What the user typed is no memory. An
    answer that was, or may have been, would bring a buddy what its user never switched on for it, or has
    switched off since. Only what a service wrote itself goes back to it when nobody knows."""
    if turn.role == "user" or turn.memory_spaces == () or turn.memory_spaces is None and service and turn.buddy_id == service:
        return True
    if not scope.memory_on:
        return False
    return scope.spaces is None or turn.memory_spaces is not None and set(turn.memory_spaces) <= set(scope.spaces)


async def _files(offer: BuddyOffer, session: Session, memory: Optional[MemoryPort],
                 timeout_s: float) -> Optional[tuple[str, ...]]:
    """The ids of this chat's files at or below the buddy's ceiling; None when they could not be read. An
    unlabelled file counts as D2."""
    chat = session.chat
    if memory is None or chat is None or not chat.attachments or question_only(offer.manifest):
        return ()
    try:
        listed = await within(lambda: memory.files(chat, buddy_scope(session, offer)), timeout_s)
    except Exception:  # noqa: BLE001
        return None
    ceiling = call_ceiling(offer)
    return tuple(f.id for f in (listed if isinstance(listed, (list, tuple)) else ())
                 if isinstance(f, FileRef) and isinstance(f.id, str) and parse_data_class(f.data_class) <= ceiling)


# --- hops for the interfaces a Class A buddy requires ---------------------------------------------------

async def resolve_needs(offer: BuddyOffer, session: Session, *, buddies: Optional[BuddyPort],
                        router: Optional[Router], cfg: SuperAgentSettings, window: Window,
                        offers: Optional[Mapping[str, BuddyOffer]] = None) -> list[Need]:
    """Look up every interface in the manifest's `requires`, and only those: its answer tool and
    who is bound to it here. Lookups only, no hop yet, so that hops can then be given out in order.
    Nothing is looked up when the model service is off: the buddy's prompt cannot run, so no hop
    is spent on findings for it. `offers` are the buddies this user has: they say what a provider may be given."""
    if offer.manifest.klass != "A" or router is None:
        return []
    wanted: dict[str, Requirement] = {}
    for requirement in offer.manifest.requires:
        if isinstance(requirement, Requirement) and isinstance(requirement.interface, str):
            wanted.setdefault(requirement.interface, requirement)
    return list(await asyncio.gather(*(_resolve(r, offer, session, buddies, cfg, window, offers or {}) for r in wanted.values())))


async def _resolve(requirement: Requirement, offer: BuddyOffer, session: Session, buddies: Optional[BuddyPort],
                   cfg: SuperAgentSettings, window: Window, offers: Mapping[str, BuddyOffer]) -> Need:
    need = Need(requirement)
    if buddies is None:
        return need.refuse("NOT_CONFIGURED")
    try:
        spec = await within(lambda: buddies.interface(requirement.interface), window.left(cfg.lookup_timeout_s))
        if not isinstance(spec, InterfaceSpec):
            return need.refuse("NOT_CONFIGURED")
        need.about = " ".join(spec.about.split()) if isinstance(spec.about, str) else ""
        tool = next((t.name for t in spec.tools if t.kind == ANSWER_KIND and isinstance(t.name, str)), None)
        if tool is None:
            return need.refuse("UNSUPPORTED_OPERATION")
        if parse_data_class(spec.data_class) > call_ceiling(offer):
            return need.refuse("ACCESS_DENIED", ABOVE_CEILING)
        provider = await within(lambda: buddies.binding(requirement.interface, session),
                                window.left(cfg.lookup_timeout_s))
    except Exception as exc:  # noqa: BLE001 - the part is missing; the reason is a code
        return need.refuse(failure_code(exc))
    if not isinstance(provider, str) or not provider:
        return need.refuse("NOT_CONFIGURED")
    if provider == offer.manifest.id:
        return need.refuse("CONFLICT", SELF_CALL)
    need.tool, need.provider = tool, provider
    if isinstance(offers.get(provider), BuddyOffer):
        need.clearance, need.ceiling = clearance(offers[provider]), call_ceiling(offers[provider])
    return need


def reserve_needs(needs: list[Need], state: RequestState) -> None:
    """Give each callable interface its hop, in the order of the manifest. No hop left: missing."""
    for need in needs:
        if need.code is None:
            try:
                need.hop = state.take_hop()
            except HopLimitReached:
                need.refuse("RATE_LIMITED", HOP_LIMIT_MESSAGE)


# --- running one buddy ---------------------------------------------------------------------------------

async def run_buddy(offer: BuddyOffer, ask: str, session: Session, state: RequestState, *,
                    buddies: Optional[BuddyPort], router: Optional[Router], memory: Optional[MemoryPort],
                    settings: Optional[Settings] = None, mode: str = "balanced", hop: Optional[int] = None,
                    follows: Sequence[Quote] = (), offers: Optional[Mapping[str, BuddyOffer]] = None, keep_s: float = 0.0,
                    on_event: OnEvent = None, context_builder: Optional[Callable[..., Any]] = None) -> BuddyResult:
    """Run one buddy on one ask and return what it gave. Never raises: a failure is a result with a
    code and a plain message. `hop` is a hop the caller already took for this run; without it the
    next one is taken here. `follows` is what the ask follows on from in an earlier message. `offers` are the
    buddies this user has: one that is called for this buddy gets no more than it is cleared for itself.
    `keep_s` is the time that whoever stands in for this buddy would need."""
    settings = settings or DEFAULTS
    refused = refusal(offer, ask, session)
    if refused is not None:
        return refused
    if hop is None:
        try:
            hop = state.take_hop()
        except HopLimitReached:
            return failed(offer, "RATE_LIMITED", HOP_LIMIT_MESSAGE)
    window = Window.open(state, settings.superagent, keep_s)
    needs = await resolve_needs(offer, session, buddies=buddies, router=router, cfg=settings.superagent,
                                window=window, offers=offers)
    reserve_needs(needs, state)
    return await run_reserved(offer, ask, session, state, hop=hop, needs=needs, window=window, buddies=buddies,
                              router=router, memory=memory, settings=settings, mode=mode, on_event=on_event,
                              context_builder=context_builder, follows=follows)


@dataclass
class _Run:
    """Everything one run needs, so that the steps below take one argument."""
    offer: BuddyOffer
    ask: str
    session: Session
    state: RequestState
    hop: int
    needs: list[Need]
    window: Window
    buddies: Optional[BuddyPort]
    router: Optional[Router]
    memory: Optional[MemoryPort]
    settings: Settings
    mode: str
    on_event: OnEvent
    context_builder: Optional[Callable[..., Any]]
    follows: Sequence[Quote] = ()
    sent_hash: str = ""                # context_hash() of what the buddy was given
    usage: dict[str, Any] = field(default_factory=dict)
    cause: Optional[str] = None        # the code behind an abstain that a model failure caused

    @property
    def cfg(self) -> SuperAgentSettings:
        return self.settings.superagent

    @property
    def request_id(self) -> str:
        return self.state.hop_request_id(self.hop)

    @property
    def ceiling(self) -> int:
        return call_ceiling(self.offer)


async def run_reserved(offer: BuddyOffer, ask: str, session: Session, state: RequestState, *, hop: int,
                       needs: list[Need], window: Window, buddies: Optional[BuddyPort], router: Optional[Router],
                       memory: Optional[MemoryPort], settings: Settings, mode: str = "balanced",
                       on_event: OnEvent = None, context_builder: Optional[Callable[..., Any]] = None,
                       follows: Sequence[Quote] = ()) -> BuddyResult:
    """Run a buddy whose hop, and whose interfaces' hops, were already given out. Writes the hop
    row and the two events. Never raises."""
    run = _Run(offer, ask, session, state, hop, needs, window, buddies, keep_local(router, session.model), memory,
               settings, mode, on_event, context_builder, follows)
    manifest = offer.manifest
    started = state.clock()
    ids = {"buddy": manifest.id, "class": manifest.klass, "hop": hop, "request_id": run.request_id,
           "parent_request_id": state.request_id}
    emit(on_event, "buddy.start", dict(ids))
    try:
        result = await (_run_class_a(run) if manifest.klass == "A" else _run_gateway(run))
    except Exception:  # noqa: BLE001 - whatever broke, the user gets a code and a plain sentence
        result = failed(offer, "INTERNAL_ERROR")
    latency_ms = int((state.clock() - started) * 1000)
    record = HopRecord(
        request_id=run.request_id, trace_id=state.trace_id, buddy=manifest.id, tool=CHAT_TOOL,
        parent_request_id=state.request_id, buddy_version=offer.pinned_version or manifest.version,
        way="class_a" if manifest.klass == "A" else "compose",
        status=result.status if result.status in ENVELOPE_STATUSES else "error",
        error_code=result.error_code or run.cause, latency_ms=latency_ms, usage=run.usage, ceiling=run.ceiling,
        hop=hop, actor=pairwise_id(session.org, manifest.id, session.user_id), org=session.org,
        room=session.room_id, context_hash=run.sent_hash)
    result.hops.insert(0, record)
    _log_hop(state, record)
    emit(on_event, "buddy.end", {**ids, "status": result.status, "error_code": result.error_code, "ms": latency_ms,
                                 "data_class": result.data_class, "missing": len(result.missing),
                                 "sources": len(result.sources), "proposals": len(result.proposals)})
    return result


def _log_hop(state: RequestState, record: HopRecord) -> None:
    """Keep the request's hop rows in hop order, whatever order the calls finished in."""
    state.hops.append(record)
    state.hops.sort(key=lambda row: row.hop)


# --- Class B and C: the chat tool through the Gateway ---------------------------------------------------

async def _run_gateway(run: _Run) -> BuddyResult:
    """One call of the buddy's chat tool. Memory is never pushed: a service buddy asks the Context
    Gateway itself, under its own token."""
    offer, manifest, cfg = run.offer, run.offer.manifest, run.cfg
    if run.buddies is None:
        return failed(offer, "UNAVAILABLE")
    lookup_s = run.window.left(cfg.lookup_timeout_s)
    talk, files = await asyncio.gather(_conversation(offer, run.session, run.memory, run.settings, lookup_s, run.state.message),
                                       _files(offer, run.session, run.memory, lookup_s))
    missing = talk.missing(run.ask, run.settings) + ([FILES_UNREAD] if files is None else [])
    turns, files = talk.turns, files or ()
    ask, quoted = worded(run.ask, run.follows, clearance(offer), (t for t in turns if t.buddy_id == manifest.id))
    payload = {"message": ask}
    limit = run.window.left(cfg.tool_timeout_s)
    ctx = CallContext(request_id=run.request_id, trace_id=run.state.trace_id, session=run.session,
                      parent_request_id=run.state.request_id, ceiling=run.ceiling, hop=run.hop,
                      conversation=turns, files=files, timeout_s=limit, quoted_class=quoted)
    run.sent_hash = context_hash({"payload": payload, "conversation": [[t.id, t.text] for t in turns], "files": files})
    try:
        envelope = await within(lambda: run.buddies.call_tool(manifest.id, CHAT_TOOL, payload, ctx), limit)
    except Exception as exc:  # noqa: BLE001 - the code is kept, the error's own text is not
        return failed(offer, failure_code(exc))
    if envelope_problem(envelope, run.ceiling):
        return failed(offer, "UPSTREAM_INVALID")
    run.usage = clean_usage(envelope.usage)
    result = BuddyResult(buddy=manifest.id, name=manifest.name, klass=manifest.klass, status=envelope.status,
                         envelope=envelope, data_class=envelope.effective_class, missing=missing,
                         memory_spaces=None if buddy_scope(run.session, offer).memory_on else _told(turns),
                         proposals=list(envelope.action_proposals))
    result.sources = prompts.envelope_sources(result)
    if envelope.status == "ok":
        result.text = envelope.text
    elif envelope.status == "abstained":
        result.user_message = envelope.abstain_reason
    elif envelope.status == "needs_input":
        result.user_message = envelope.text or NEEDS_INPUT_MESSAGE
    else:
        result.user_message = JOB_MESSAGE
    return result


# --- Class A: the Super-Agent runs the buddy's own prompt -----------------------------------------------

async def _run_class_a(run: _Run) -> BuddyResult:
    offer, manifest, cfg = run.offer, run.offer.manifest, run.cfg
    result = BuddyResult(buddy=manifest.id, name=manifest.name, klass="A", data_class=D0)
    if run.router is None:             # the model service is off: nothing is fetched for a prompt nobody can run
        return _model_failed(run, result, "UNAVAILABLE")
    model_limit = parse_data_class(run.session.model.max_data_class)
    prompt_limit = min(run.ceiling, model_limit)
    talk = await _conversation(offer, run.session, run.memory, run.settings, run.window.left(cfg.lookup_timeout_s), run.state.message)
    turns = tuple(t for t in talk.turns if t.data_class <= model_limit)
    talk.left_out += len(talk.turns) - len(turns)
    result.missing += talk.missing(run.ask, run.settings)
    ask, quoted = worded(run.ask, run.follows, min(clearance(offer), model_limit), (t for t in turns if t.buddy_id == manifest.id))
    package, *findings = await asyncio.gather(
        _context(run, ask, turns, prompt_limit), *(_finding(run, need, prompt_limit) for need in run.needs))
    result.package = package
    for finding in findings:
        if finding.record is not None:
            result.hops.append(finding.record)
        if not finding.ok:
            result.missing.append(f"{finding.need.label}: {finding.reason}")
            result.asks_back = result.asks_back or finding.asks_back
    told = [f for f in findings if f.ok or f.quoted]       # what a provider says counts, an answer or a reason
    result.data_class = highest_class([D0, quoted, *(f.data_class for f in told), *(f.quoted_class for f in told)])
    result.memory_spaces = None if told else ()            # it may have read memory: FloOrch does not know which
    blocked = next((f for f in findings if not f.ok and not f.need.requirement.optional), None)
    if blocked is not None:
        result.status, result.error_code, result.quoted = "failed", blocked.code or "UNAVAILABLE", blocked.quoted
        result.user_message = REQUIRED_MISSING_MESSAGE.format(
            name=manifest.name, interface=blocked.need.label, reason=blocked.reason)
        return result
    result.missing += prompts.package_gaps(package)
    if package is None and _indexes(manifest, run.session):
        result.missing.append(CONTEXT_MISSING)
    used = [f for f in findings if f.ok]
    messages = prompts.class_a_messages(
        manifest, ask, package, turns,
        [{"label": f.need.label, "text": f.text} for f in used],
        result.missing, run.session.today)
    run.sent_hash = context_hash(messages)
    call, code = await ask_model(run.router, messages, mode="eco" if manifest.models_quality == "eco" else run.mode,
                                 task_type=None, difficulty=None, max_tokens=answer_tokens(
                                     run.session.model, run.settings.retrieval, cfg.answer_max_tokens),
                                 timeout_s=run.window.left(cfg.model_call_timeout_s))
    if call is not None:
        result.calls.append(call)
        run.usage = {"model_calls": 1, "input_tokens": call.tokens_in, "output_tokens": call.tokens_out,
                     "latency_ms": call.latency_ms}
    if code is not None:
        return _model_failed(run, result, code)
    result.text = call.text.strip() if call.finish_reason != "length" else f"{call.text.strip()}\n\n{CUT_OFF_NOTE}"
    result.sources = prompts.cited(result.text, prompts.item_sources(package) + [s for f in used for s in f.sources])
    read = [package.data_class] if package is not None and package.data_class is not None else []
    result.data_class = highest_class([result.data_class, *read, *(t.data_class for t in turns)])
    result.memory_spaces = all_spaces([result.memory_spaces, _told(turns), package.memory_spaces if package is not None else ()])
    return result


def _told(turns: Sequence[Turn]) -> Optional[tuple[str, ...]]:
    """The memory areas that the turns a buddy was given may tell about."""
    return all_spaces(t.memory_spaces for t in turns if t.role != "user")


def _model_failed(run: _Run, result: BuddyResult, code: str) -> BuddyResult:
    """The model gave nothing usable: the manifest's on_failure decides (baseline 4.1)."""
    result.user_message = MODEL_FAILED_MESSAGE.format(name=run.offer.manifest.name)
    if run.offer.manifest.on_failure == "abstain":
        result.status, run.cause = "abstained", code
    else:
        result.status, result.error_code = "failed", code
        result.user_message = USER_MESSAGES[code]
    return result


def _indexes(manifest: BuddyManifest, session: Session) -> list[str]:
    """What a Class A buddy's context may be drawn from: its manifest and the chat decide."""
    indexes = []
    if manifest.memory_read:
        indexes.append("memories")
    if manifest.sources != "none":
        indexes.append("knowledge")
    if session.chat is not None and session.chat.attachments:
        indexes.append("documents")
    return indexes


async def _context(run: _Run, ask: str, turns: tuple[Turn, ...], prompt_limit: int) -> Optional[ContextPackage]:
    """The buddy's context package, read under the buddy's own scope. None when there is nothing
    to read or it could not be read. Never raises."""
    manifest = run.offer.manifest
    indexes = _indexes(manifest, run.session)
    if not indexes or run.memory is None:
        return None
    fixed = (estimate_tokens(prompts.class_a_system(manifest)) + estimate_tokens(prompts.render_turns(turns))
             + len(run.needs) * run.cfg.handoff_tokens)
    try:
        builder = run.context_builder
        if builder is None:
            from ..memory.orchestrator import build_context as builder      # imported when first needed
        package = await within(lambda: builder(
            ask, buddy_scope(run.session, run.offer), run.session.model, run.session.chat, None,
            memory=run.memory, router=run.router, settings=run.settings, plan_id=run.session.plan_id,
            indexes=indexes, recent=turns, fixed_prompt_tokens=fixed, request_id=run.request_id,
            clock=run.state.clock, on_event=lambda name, data: emit(run.on_event, name, data), today=run.session.today,
            time_limit_s=run.window.left(run.cfg.tool_timeout_s, run.cfg.answer_reserve_s)),
            run.window.left(run.cfg.tool_timeout_s))
    except Exception:  # noqa: BLE001 - no context is said in the answer, it does not end the run
        return None
    return _guarded(package, run.ceiling, prompt_limit) if isinstance(package, ContextPackage) else None


def _guarded(package: ContextPackage, ceiling: int, prompt_limit: int) -> ContextPackage:
    """The Super-Agent offers a buddy only data at or below its ceiling, and a prompt only data the
    model path may receive (baseline 3.1, checkpoint 1). The memory side already applies both; this
    is the second lock. A buddy gets no chat history through its package."""
    omitted = Omitted(package.omitted.count, dict(package.omitted.reasons))
    kept = []
    for item in package.items:
        label = parse_data_class(item.data_class)
        if label <= prompt_limit:
            kept.append(item)
        else:
            omitted.add("over_ceiling" if label > ceiling else "model_path")
    files = [f for f in package.files if parse_data_class(f.data_class) <= prompt_limit]
    return replace(package, items=kept, omitted=omitted, files=files, history=HistoryBlock())


async def _finding(run: _Run, need: Need, prompt_limit: int) -> _Finding:
    """Call one required interface's answer tool: one hop, through the Gateway, which decides who
    answers. Only a handoff summary of an `ok` answer at or below the limits is passed on. Never raises."""
    finding = _Finding(need, reason=need.reason, code=need.code)
    if need.code is not None or need.hop is None:
        return finding
    state, cfg, interface = run.state, run.cfg, need.requirement.interface
    request_id = state.hop_request_id(need.hop)
    purpose = need.requirement.purpose
    if purpose not in PURPOSES and not str(purpose).startswith("share_with:"):
        purpose = "processing"
    limit = run.window.left(cfg.tool_timeout_s, cfg.answer_reserve_s)      # a slow helper must not cost the answer
    ceiling = min(run.ceiling, need.ceiling)                               # the lowest in the chain
    ask, finding.quoted_class = worded(run.ask, run.follows, min(run.ceiling, need.clearance))
    payload = {"message": ask}
    ctx = CallContext(request_id=request_id, trace_id=state.trace_id, session=run.session,
                      parent_request_id=run.request_id, purpose=purpose, ceiling=ceiling, hop=need.hop,
                      chain=(run.offer.manifest.id,), timeout_s=limit, quoted_class=finding.quoted_class)
    ids = {"interface": interface, "buddy": need.provider, "hop": need.hop, "request_id": request_id,
           "parent_request_id": run.request_id}
    emit(run.on_event, "interface.start", dict(ids))
    started = state.clock()
    envelope: Optional[Envelope] = None
    try:
        envelope = await within(lambda: run.buddies.call_interface(interface, need.tool, payload, ctx), limit)
        if envelope_problem(envelope, ceiling):
            envelope, finding.code = None, "UPSTREAM_INVALID"
    except Exception as exc:  # noqa: BLE001
        finding.code = failure_code(exc)
    _weigh(finding, envelope, prompt_limit, run.settings)
    latency_ms = int((state.clock() - started) * 1000)
    finding.record = HopRecord(
        request_id=request_id, trace_id=state.trace_id, buddy=need.provider or "", tool=need.tool or "",
        parent_request_id=run.request_id, interface=interface, way="compose",
        status=envelope.status if envelope is not None else "error",
        error_code=finding.code if envelope is None else None,
        latency_ms=latency_ms, usage=clean_usage(envelope.usage) if envelope is not None else {}, ceiling=ceiling,
        hop=need.hop, actor=pairwise_id(run.session.org, need.provider or "", run.session.user_id),
        org=run.session.org, room=run.session.room_id, context_hash=context_hash(payload))
    _log_hop(state, finding.record)
    emit(run.on_event, "interface.end", {**ids, "status": finding.record.status, "error_code": finding.code,
                                         "ms": latency_ms, "passed_on": finding.ok})
    return finding


def _weigh(finding: _Finding, envelope: Optional[Envelope], prompt_limit: int, settings: Settings) -> None:
    """Decide what of an interface's answer is passed on: a summary, or the plain reason why not."""
    from .compose import handoff_summary       # compose builds on this module, so the import waits until here
    if envelope is None:
        finding.reason = USER_MESSAGES[finding.code or "INTERNAL_ERROR"]
        return
    passable = envelope.effective_class <= prompt_limit
    if envelope.status == "ok" and passable:
        provider = BuddyResult(buddy=finding.need.provider or "", name=finding.need.label, status="ok",
                               text=envelope.text, envelope=envelope)
        finding.text = handoff_summary(provider, settings)
        finding.data_class = envelope.effective_class
        finding.sources = prompts.envelope_sources(provider)
    if finding.ok:
        return
    if envelope.status == "ok":
        finding.code, finding.reason = "ACCESS_DENIED", ABOVE_CEILING
    elif envelope.status in ("abstained", "needs_input") and passable and (envelope.abstain_reason or envelope.text):
        said = envelope.abstain_reason if envelope.status == "abstained" else envelope.text
        finding.code, finding.asks_back = "NOT_FOUND", envelope.status == "needs_input"
        finding.quoted, finding.data_class = True, envelope.effective_class
        finding.reason = trim_to_tokens(" ".join(said.split()), settings.superagent.handoff_tokens)
    else:
        finding.code, finding.reason = "UNAVAILABLE", NO_USABLE_ANSWER
