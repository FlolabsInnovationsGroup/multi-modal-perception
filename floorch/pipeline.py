"""One user request, end to end: FloOrch decides, the parts of FloBrain do the work.

  1 route      the Super-Agent picks one buddy, several, or general chat
  2 memory     what to recall, under the rights of whoever will read it
  3 execute    general chat | one buddy | buddies and general chat side by side | a split task
  4 integrate  one answer, what it rests on, what is missing; proposed actions are shown, never run
  5 log        ids, times, counts and codes; never text

Everything is reached through the ports of `floorch.contracts`. A part that fails, or that may not be
used here, makes the answer smaller, never silent: the answer says what is missing. Nothing here falls
back to another model or to ready-made text without saying so.

Every wait has a limit: what the request has left, minus what the steps after it still need.
"""
from __future__ import annotations

import asyncio
import re
import time
import uuid
from collections import Counter
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Any, Callable, Iterable, Optional

from . import prompts
from .client import TRACE_ID, CallResult, Router
from .contracts import (
    D0, BuddyOffer, BuddyPort, BuddyResult, ComposeStep, ContextPackage, Embedder, HopRecord, MemoryPort, Omitted, RequestState,
    RouteDecision, Session, TurnResult, all_spaces, highest_class, keep_local, parse_data_class,
)
from .executor import OUT_OF_TIME, BuddyOutcome, SubtaskRecord, cut_off
from .memory.budget import MS_PER_S, answer_tokens, window_of
from .memory.orchestrator import OMIT_BUDGET, build_context
from .orchestrator import orchestrate
from .plan import make_plan
from .pool import estimate_tokens
from .settings import DEFAULTS, Settings
from .superagent import USER_MESSAGES, compose_answer, route, run_buddy, run_steps, usable
from .superagent.compose import prepare_steps, reason_for_model, reason_line, run_step
from .superagent.routing import REGISTRY_DOWN, ROUTE_ERROR, question_for, read_offers, time_cut, within
from .textutil import refers_to_past, says_little, words

GENERAL = "FloBrain"                 # the name of general chat's own part in a combined answer
CITE_RE = re.compile(r"\s*\[\d+\]")
JOB_FIELDS = ("id", "state", "poll_after_s")         # of a job that a buddy started (baseline 4.4)

# When a buddy picked by the router fails for one of these reasons, general chat still works (baseline
# 11.2). For the others (consent, access, a cap) the user has to act, so they are told that instead.
GENERAL_STILL_WORKS = frozenset({
    "TIMEOUT", "UNAVAILABLE", "UPSTREAM_INVALID", "INTERNAL_ERROR", "NOT_CONFIGURED", "RATE_LIMITED"})

EMPTY_MESSAGE = "There is no message to answer."
TOO_LONG = "This message is too long to be answered here. Shorten it, or attach the text as a file where that is possible."
NO_MODEL = "FloBrain cannot write an answer right now, because the model service did not respond."
SLOW_MODEL = "FloBrain cannot write an answer right now, because the model service took too long."
NO_TIME = "FloBrain had no time left to write an answer. Please try again."
FOUND_ANYWAY = "This is what it found:"
FOUND_NOTHING = "It found nothing stored that matches the question either."
TASK_TOO_LONG = "This task took too long, so it was stopped. Try a smaller part of it."
TASK_FAILED = "Something went wrong while working on this task."
WENT_WRONG = "Something went wrong while answering. Please try again."
STRONGER = "The first tries at \"{title}\" gave no usable answer, so a stronger model was asked for it."
# Why a call gave no answer, as it stands next to a part of a split task -> the code for the server, and what general chat
# says instead of an answer. The sentence names the real reason: a healthy service is never blamed for the time or the size.
MODEL_GAVE_NOTHING = "the model service gave no answer"
MODEL_TOO_SLOW = "the model service took too long"
TOO_BIG = "the text was too long for the model in use"
NO_ANSWER = {MODEL_GAVE_NOTHING: ("UNAVAILABLE", NO_MODEL), MODEL_TOO_SLOW: ("TIMEOUT", SLOW_MODEL),
             OUT_OF_TIME: ("TIMEOUT", NO_TIME), TOO_BIG: ("INVALID_INPUT", TOO_LONG)}
NO_REGISTRY = "The buddies could not be reached just now, so this was answered without them."
NO_SUCH_BUDDY = "This buddy was not found. It may not exist here, or you may not have access to it."
TURNS_HELD_BACK = "Some earlier turns of this chat were not shown to this model, because it is not cleared for them."
NOT_ASKED = "{name} fits a part of this, but one message may not use more buddies. General chat answered that part."
QUESTION_ONLY = "{name} only gets the question itself, so it did not see what else you wrote."
SHOWN_ONLY_TO_YOU = "(Answered. Its data class is above what the model may receive, so only the user is shown the text.)"


class _Steady:
    """The router as one request uses it. Every call has a time limit, a prompt that cannot fit the window
    of the model path is not sent, and a call that fails gives one plain reason: the raw error can hold the
    prompt, a host name or a provider's message, and the task splitter shows its reasons."""

    def __init__(self, inner: Router, limit_s: float, lookup_s: float, window: int) -> None:
        self.inner, self.limit_s, self.lookup_s, self.window = inner, limit_s, lookup_s, window

    async def chat(self, messages: list[dict], **kwargs: Any) -> CallResult:
        if _tokens_of(messages) + int(kwargs.get("max_tokens") or 0) > self.window:
            return CallResult(text="", error=TOO_BIG)
        try:
            call = await within(lambda: self.inner.chat(messages, **kwargs), self.limit_s)
        except asyncio.TimeoutError:
            return CallResult(text="", error=MODEL_TOO_SLOW)
        except Exception:  # noqa: BLE001 - whatever it raised, the caller handles a failed call
            return CallResult(text="", error=MODEL_GAVE_NOTHING)
        if not isinstance(call, CallResult) or not isinstance(call.text, str):
            return CallResult(text="", error=MODEL_GAVE_NOTHING)
        return call if call.ok else replace(call, error=MODEL_GAVE_NOTHING)

    async def suggest(self, task_type: str, difficulty: str, mode: str) -> Optional[dict]:
        try:
            return await within(lambda: self.inner.suggest(task_type, difficulty, mode), self.lookup_s)
        except Exception:  # noqa: BLE001 - only explains a choice, never needed for an answer
            return None


def _tokens_of(messages: list[dict]) -> int:
    return sum(estimate_tokens(str(m.get("content") or "")) for m in messages)


def _steady(router: Optional[Router], session: Session, cfg: Settings, limit_s: float) -> Optional[Router]:
    if router is None:
        return None
    return keep_local(_Steady(router, limit_s, cfg.superagent.lookup_timeout_s, window_of(session.model, cfg.retrieval)),
                      session.model)


@dataclass
class _Request:
    """What every step of one request needs."""
    message: str
    session: Session
    state: RequestState
    router: Optional[Router]           # for a chat answer and everything before it
    agents: Optional[Router]           # for the agents of a split task, which may write for longer
    memory: MemoryPort
    buddies: Optional[BuddyPort]
    embedder: Optional[Embedder]
    cfg: Settings
    mode: str
    emit: Callable[[str, dict[str, Any]], None]
    debug: bool = False
    calls: list[tuple[str, CallResult]] = field(default_factory=list)

    @property
    def ports(self) -> dict[str, Any]:
        """The arguments every Super-Agent call takes."""
        return {"buddies": self.buddies, "router": self.router, "memory": self.memory, "settings": self.cfg,
                "mode": self.mode, "on_event": self.emit}


async def handle_request(
    message: str, session: Session, *, router: Optional[Router], memory: MemoryPort, buddies: Optional[BuddyPort] = None,
    embedder: Optional[Embedder] = None, settings: Optional[Settings] = None, mode: str = "balanced",
    split: Optional[bool] = None, correction: Optional[str] = None, request_id: Optional[str] = None,
    trace_id: Optional[str] = None, on_event: Optional[Callable[[str, dict[str, Any]], None]] = None, debug: bool = False,
    clock: Callable[[], float] = time.monotonic,
) -> TurnResult:
    """Answer one message. `split`: None lets a long message be split into subtasks, True and False force it.
    `correction`: the buddy id (or "general") the user chose instead of the last routing decision. `request_id` and
    `trace_id` are the server's own, when it has them. A corrected message needs a new request id: the ids of the buddy
    calls are made from it, and the same id stands for the same call. The trace id goes along with every buddy call, model
    call and event.

    `result.status` says whether there is an answer to the message, `result.error_code` why not.
    Store the answer with `result.data_class`, `.memory_spaces`, `.private`, `.buddy_id`, `.buddies` and `.asks_back`
    on its turn. They decide who may see it later as conversation, and where a follow-up goes. Set `session.now` to the
    user's own time; without it the clock of this machine says what day it is. With `debug` an unexpected error is
    raised instead of being answered with a plain sentence."""
    cfg = settings or DEFAULTS
    session = session if session.now is not None else replace(session, now=datetime.now().astimezone())
    started = clock()
    state = RequestState(str(request_id or uuid.uuid4()), str(trace_id or uuid.uuid4().hex),    # as `traceparent` has it (4.3)
                         cfg.superagent.max_buddy_hops, started + cfg.superagent.request_budget_s, clock, message=message)
    req = _Request(message, session, state, _steady(router, session, cfg, cfg.superagent.model_call_timeout_s),
                   _steady(router, session, cfg, cfg.pipeline.split_call_timeout_s), memory, buddies, embedder, cfg, mode,
                   _quiet(on_event, state.trace_id), debug)
    result = TurnResult(state.request_id, state.trace_id, message)
    req.emit("request.start", {"request_id": state.request_id, "reader": session.reader, "words": len(words(message))})

    trace = TRACE_ID.set(state.trace_id)
    try:
        problem = _cannot_take(message, session, cfg)
        if problem:
            result.fail("INVALID_INPUT", problem)
        elif not (_may_split(req, split, correction) and await _run_split(req, result)):
            await _route_and_run(req, result, correction)
        await _finish(req, result)
    except Exception as exc:  # noqa: BLE001 - one request must never take the chat down with it
        if debug:
            raise
        if not result.answer:
            result.fail("INTERNAL_ERROR", WENT_WRONG)
        req.emit("request.failed", {"request_id": state.request_id, "error": type(exc).__name__})
    finally:
        TRACE_ID.reset(trace)
    result.seconds = clock() - started
    req.emit("request.end", {"request_id": state.request_id, "path": result.path, "status": result.status,
                             "error_code": result.error_code, "seconds": round(result.seconds, 3)})
    return result


def _quiet(on_event: Optional[Callable], trace_id: str) -> Callable[[str, dict[str, Any]], None]:
    """An event listener that fails must never break a request. Every event names the trace it belongs to."""
    def emit(kind: str, payload: dict[str, Any]) -> None:
        if on_event is None:
            return
        try:
            on_event(kind, {"trace_id": trace_id, **payload})
        except Exception:  # noqa: BLE001
            pass
    return emit


def _cannot_take(message: str, session: Session, cfg: Settings) -> Optional[str]:
    """Why a message is not answered at all. The model's window limits it, and for an anonymous visitor a fixed cap as
    well, because everybody can send one (Memory changes 27)."""
    if not message.strip():
        return EMPTY_MESSAGE
    room = window_of(session.model, cfg.retrieval) * (1 - cfg.retrieval.answer_room) - cfg.retrieval.fixed_prompt_tokens
    if session.reader == "website":
        room = min(room, cfg.pipeline.website_message_tokens)
    return TOO_LONG if estimate_tokens(message) > room else None


# --- route, then run -----------------------------------------------------------------------------

async def _route_and_run(req: _Request, result: TurnResult, correction: Optional[str]) -> None:
    offers: dict[str, BuddyOffer] = {}
    decision = RouteDecision(req.state.request_id, note="no buddies here")
    if req.buddies is not None:
        decision, offers, calls = await route(req.message, req.session, req.state, buddies=req.buddies, router=req.router,
                                              embedder=req.embedder, settings=req.cfg, correction=correction,
                                              memory=req.memory, on_event=req.emit)
        req.calls += [("route confirm", c) for c in calls]
    result.route = decision
    if decision.note.split(";")[0] in (REGISTRY_DOWN, ROUTE_ERROR) and not decision.chosen:
        result.notes.append(NO_REGISTRY)
    result.notes += [QUESTION_ONLY.format(name=offers[b].manifest.name) for b in decision.question_only if b in offers]
    result.missing += [NOT_ASKED.format(name=offers[b].manifest.name) for b in decision.not_asked if b in offers]
    if decision.steps:
        await _run_composed(req, result, decision, offers)
    elif decision.chosen:
        await _run_one_buddy(req, result, decision, offers)
    else:
        await _run_general(req, result, decision, offers)


async def _run_general(req: _Request, result: TurnResult, decision: RouteDecision, offers: dict[str, BuddyOffer]) -> None:
    part = await _general_part(req, req.message)
    result.path, result.package, result.answer = "general", part.package, part.text or part.user_message
    result.sources = part.sources
    result.missing += part.missing
    _set_status(result, part)
    _set_labels(result, part)
    if decision.suggestion in offers:
        result.notes.append(f"{offers[decision.suggestion].manifest.name} may be able to help with this.")


async def _run_one_buddy(req: _Request, result: TurnResult, decision: RouteDecision, offers: dict[str, BuddyOffer]) -> None:
    result.path, offer = "buddy", offers.get(decision.chosen)
    picked = decision.method in ("intent", "confirmed")
    if offer is None or not usable(offer, req.session):         # missing and not allowed are not told apart
        code = "UNAVAILABLE" if decision.note == REGISTRY_DOWN else "NOT_FOUND"
        part = BuddyResult(buddy=decision.chosen or "", status="failed", error_code=code,
                           user_message=NO_SUCH_BUDDY if code == "NOT_FOUND" else USER_MESSAGES[code])
    else:
        # General chat stands in for a buddy that the router picked, so the time for that is kept back.
        part = await run_buddy(offer, decision.ask or req.message, req.session, req.state, follows=decision.follows, offers=offers,
                               keep_s=req.cfg.superagent.stand_in_s if picked else 0.0, **req.ports)
    req.calls += [(part.buddy, c) for c in part.calls]
    result.buddy_results = [part]
    if part.status == "failed" and picked and part.error_code in GENERAL_STILL_WORKS:
        general = await _general_part(req, req.message)
        result.path, result.package, result.sources = "general", general.package, general.sources
        _set_status(result, general)
        _set_labels(result, general)
        result.missing += [reason_line(part), *general.missing]
        stands_in = f" General chat answers instead.\n\n{general.text}" if general.ok else f"\n\n{general.user_message}"
        result.answer = f"{part.name or part.buddy} was picked for this but did not answer. {part.user_message}{stands_in}"
        return
    result.answer = _text_of(part)
    result.package, result.sources = part.package, list(part.sources)
    _set_status(result, part)
    _set_labels(result, part)
    result.missing += part.missing
    if picked and part.ok:
        result.notes.append(f"{part.name} was picked from your message. You can choose another buddy or general chat.")


def _text_of(part: BuddyResult) -> str:
    """What the user reads from one buddy. A Class A buddy says when it had no source (baseline, rule 6)."""
    text = part.text if part.ok else (part.user_message or part.text)
    return f"{text}\n\n{prompts.SOURCES_USED_NONE}" if part.ok and part.klass == "A" and not part.sources else text


async def _run_composed(req: _Request, result: TurnResult, decision: RouteDecision, offers: dict[str, BuddyOffer]) -> None:
    """Buddies side by side, and general chat for the part no buddy takes; then one answer."""
    jobs: list[Any] = [run_steps(decision.steps, offers, req.session, req.state, **req.ports)]
    if decision.rest:
        jobs.append(_general_part(req, decision.rest, keep_s=req.cfg.superagent.answer_reserve_s))
    done = await asyncio.gather(*jobs)
    parts: list[BuddyResult] = list(done[0])
    for part in parts:
        req.calls += [(part.buddy, c) for c in part.calls]
    result.buddy_results = list(parts)
    if decision.rest:
        general = done[1]
        result.package, result.with_general = general.package, general.ok
        parts.append(general)
    for part in parts:                      # each part numbers its own sources, so the numbers mean nothing together
        part.text = CITE_RE.sub("", part.text)
    answer, call, missing = await compose_answer(req.message, parts, req.session, req.state, router=req.router,
                                                 settings=req.cfg, mode=req.mode)
    if call is not None:
        req.calls.append(("compose", call))
    result.path, result.answer = "composed", answer
    result.missing += missing
    result.sources = _unnumbered(s for p in parts for s in p.sources)
    _set_status(result, *parts)
    _set_labels(result, *parts)


def _failure(part: BuddyResult) -> Optional[str]:
    """The code of a part that gave nothing because something broke. None when it responded: with an answer, its reason for
    having none, a question or a job. A Class A buddy may abstain because its model failed: that code is in its hop row."""
    if part.status == "failed":
        return part.error_code or "INTERNAL_ERROR"
    return part.hops[0].error_code if part.hops else None


def _set_status(result: TurnResult, *parts: BuddyResult) -> None:
    """One part that responded is enough for an answer. When none did, the server gets the code of the first."""
    codes = [_failure(part) for part in parts]
    if codes and all(codes):
        result.status, result.error_code = "failed", codes[0]


def _unnumbered(sources: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """Sources without their numbers, for an answer in which those numbers mean nothing."""
    return [{k: v for k, v in s.items() if k != "n"} for s in sources]


# --- general chat: memory, then a model -------------------------------------------------------------

async def _recall(req: _Request, ask: str, keep_s: float = 0.0) -> ContextPackage:
    session, cfg = req.session, req.cfg
    limit = time_cut(req.state, cfg.retrieval.time_budget_ms / MS_PER_S, cfg.superagent.answer_reserve_s + keep_s)
    return await build_context(ask, session.scope(), session.model, session.chat, memory=req.memory, router=req.router,
                               settings=cfg, plan_id=session.plan_id, request_id=req.state.request_id,
                               clock=req.state.clock, on_event=req.emit, debug=req.debug, time_limit_s=limit,
                               today=session.today)


async def _general_part(req: _Request, ask: str, keep_s: float = 0.0) -> BuddyResult:
    """General chat's own part, in the shape of a buddy's result so that it can be combined with others.
    `keep_s` is the time the step after it needs."""
    package, messages = _fitted(req, ask, await _recall(req, ask, keep_s))
    gaps, label = prompts.package_gaps(package), package.data_class
    call = await _ask_model(req, messages, keep_s)
    part = BuddyResult(buddy="", name=GENERAL, klass="", package=package, sources=prompts.item_sources(package),
                       missing=gaps, data_class=D0 if label is None else label, memory_spaces=package.memory_spaces)
    part.text = prompts.without_fence(call.text) if call.ok else ""
    if part.text:
        part.sources = prompts.cited(part.text, part.sources)
        if cut_off(call):
            part.text += "\n\n(The answer was cut off at the length limit.)"
    else:
        why = call.error if call.error in NO_ANSWER else MODEL_GAVE_NOTHING
        part.status, part.error_code = "failed", NO_ANSWER[why][0]
        part.user_message = _no_answer(why, package, gaps)
    return part


def _answer_room(req: _Request) -> int:
    return answer_tokens(req.session.model, req.cfg.retrieval, req.cfg.pipeline.answer_max_tokens)


def _fitted(req: _Request, ask: str, package: ContextPackage) -> tuple[ContextPackage, list[dict]]:
    """The finished prompt of general chat, and the package as it stands in it. The package is inside its ceiling, but
    what the prompt adds to it (the lines around every earlier answer, the rest of a longer message) can still be too much
    for a small window. Then what matters least goes out until the prompt fits; the question never does."""
    kind = req.session.chat.chat_kind if req.session.chat else "brain"
    question = ask if ask == req.message else prompts.one_part(ask, req.message)
    room = window_of(req.session.model, req.cfg.retrieval) - _answer_room(req)

    def prompt_with(held: ContextPackage) -> list[dict]:
        gaps = prompts.package_gaps(held)
        return prompts.answer_messages(question, held, chat_kind=kind, missing=gaps, today=req.session.today)

    messages = prompt_with(package)
    while (over := _tokens_of(messages) - room) > 0:
        smaller = _without_the_least(package, over)
        if smaller is None:                # only the question is left: the call will say that it is too long
            break
        package, messages = smaller, prompt_with(smaller)
    return package, messages


def _without_the_least(package: ContextPackage, tokens: int) -> Optional[ContextPackage]:
    """The package about `tokens` smaller, or as small as it gets. The lowest ranked items go first, and it is said like of
    any other item without room; then the oldest of the chat, summaries before turns, and its list of files last. None when
    nothing is left to take out."""
    items, history, files = package.items, package.history, package.files
    least_first = [("items", prompts.item_line(len(items), item)) for item in reversed(items)]
    least_first += [("summaries", summary.text) for summary in history.summaries]
    least_first += [("turns", prompts.turn_message(turn)["content"]) for turn in history.recent]
    least_first += [("files", file.name) for file in reversed(files)]
    gone, taken = Counter(), Counter()                 # rows and tokens, of each kind
    for kind, text in least_first:
        if taken.total() >= tokens:
            break
        gone[kind] += 1
        taken[kind] += estimate_tokens(text)
    if not gone:
        return None
    omitted = Omitted(package.omitted.count, dict(package.omitted.reasons))
    omitted.add(OMIT_BUDGET, gone["items"])
    withheld = Counter(package.withheld) + Counter({OMIT_BUDGET: gone["items"]})
    return replace(package, items=items[:len(items) - gone["items"]], files=files[:len(files) - gone["files"]],
                   history=history.without_oldest(gone["turns"], gone["summaries"], taken["turns"] + taken["summaries"]),
                   omitted=omitted, withheld=dict(withheld), token_estimate=max(package.token_estimate - taken.total(), 0))


async def _ask_model(req: _Request, messages: list[dict], keep_s: float = 0.0) -> CallResult:
    """The answer itself: one FloRouter call, cut to the time that is left. FloRouter labels it and picks the model."""
    longest = req.cfg.superagent.model_call_timeout_s
    limit = time_cut(req.state, longest, keep_s)
    if req.router is None:
        call = CallResult(text="", error=MODEL_GAVE_NOTHING)
    else:
        try:
            call = await within(lambda: req.router.chat(messages, mode=req.mode, task_type=None, difficulty=None,
                                                        max_tokens=_answer_room(req)), limit)
        except asyncio.TimeoutError:       # the model had all the time it may have, or the request had less left
            call = CallResult(text="", error=OUT_OF_TIME if limit < longest else MODEL_TOO_SLOW)
    req.calls.append(("answer", call))
    return call


def _no_answer(why: str, package: ContextPackage, gaps: list[str]) -> str:
    """Say plainly why there is no answer, and still hand over what the search found (guide p18). "Found
    nothing" is only said when everything could be read. What was too long says nothing about what is stored."""
    said = NO_ANSWER[why][1]
    if not package.items:
        return said if gaps or why == TOO_BIG else f"{said} {FOUND_NOTHING}"
    return "\n".join([f"{said} {FOUND_ANYWAY}", *(prompts.item_line(n, i) for n, i in enumerate(package.items, 1))])


def _set_labels(result: TurnResult, *parts: BuddyResult) -> None:
    """What the answer has to be stored with: the highest data class of all that went into these parts, None
    when nothing did, the memory areas they may tell about, and whether one of them is private. The reason
    a buddy or its helper gives for not answering is its text too, so it counts."""
    buddies = [p for p in parts if p.buddy and (p.ok or p.envelope is not None or p.quoted)]
    general = [p.package for p in parts if not p.buddy and p.package is not None]
    result.data_class = highest_class([*(p.data_class for p in buddies),
                                       *(g.data_class for g in general if g.data_class is not None)])
    result.memory_spaces = all_spaces([*(p.memory_spaces for p in buddies), *(g.memory_spaces for g in general)])
    result.private = any(g.private for g in general)


# --- a big task, split into subtasks --------------------------------------------------------------------

def _may_split(req: _Request, split: Optional[bool], correction: Optional[str]) -> bool:
    """Only a member's own chat, and only when no buddy was asked for by name."""
    session = req.session
    if split is False or req.router is None or session.reader != "main_chat" or session.pinned_buddy or correction:
        return False
    return split is True or len(words(req.message)) >= req.cfg.pipeline.split_min_words


async def _run_split(req: _Request, result: TurnResult) -> bool:
    """Ask the manager for a plan; run it if it has several parts. False: answer the message as one."""
    limits = req.cfg.pipeline
    offers, reached = await _usable_offers(req)
    try:
        plan, manager = await within(lambda: make_plan(
            req.router, req.message, limits.max_subtasks,
            [(b, o.manifest.name, o.manifest.summary) for b, o in offers.items()], min(req.state.hops_left, len(offers)),
            req.session.today), time_cut(req.state, req.cfg.superagent.model_call_timeout_s))
    except asyncio.TimeoutError:           # no plan in time: the message is answered as one
        return False
    req.calls += [("manager", c) for c in manager]
    if not plan.split:
        return False

    req.state.deadline = req.state.clock() + limits.split_budget_s         # a job from here on, not a chat turn
    names = {s.id: f"s{n}" for n, s in enumerate(plan.subtasks, 1)}        # the manager's own ids may say too much for a log
    req.emit("split.plan", {"subtasks": [{"id": names[s.id], "agent": s.agent, "task_type": s.task_type, "difficulty": s.difficulty,
                                          "depends_on": [names[d] for d in s.depends_on]} for s in plan.subtasks]})
    result.path, result.package = "split", await _recall(req, req.message)
    gaps = prompts.package_gaps(result.package)
    plan.facts += gaps                     # every agent is told what is missing, so that none makes it up
    steps = [ComposeStep(s.id, s.buddy, question_for(offers[s.buddy], s.instruction, req.message, req.cfg))
             for s in plan.subtasks if s.buddy]
    ready = await prepare_steps(steps, offers, req.session, req.state, buddies=req.buddies, router=req.router,
                                settings=req.cfg)
    waiting = {step.step.id: step for step in ready}
    parts: dict[str, BuddyResult] = {}
    limit = parse_data_class(req.session.model.max_data_class)

    async def by_buddy(sub: Any) -> BuddyOutcome:
        """What a buddy says goes to the other agents only at or below the model path, whatever it says."""
        part = parts[sub.id] = await run_step(waiting[sub.id], req.session, req.state, **req.ports)
        req.calls.extend((part.buddy, c) for c in part.calls)
        part.text = CITE_RE.sub("", part.text)             # it numbered its own sources
        if not part.ok:
            return BuddyOutcome(False, why=reason_for_model(part, limit))
        shown = part.text if parse_data_class(part.data_class) <= limit else SHOWN_ONLY_TO_YOU
        return BuddyOutcome(True, shown, f"answered by {part.name}")

    recalled, said = prompts.memory_lines(result.package, req.cfg.retrieval.recent_turns_kept)
    try:
        result.run = await within(lambda: orchestrate(
            req.message, req.agents, mode=req.mode, plan=plan, memory_lines=recalled, chat_lines=said,
            buddy_runner=by_buddy, save=False, verify=False, on_event=lambda kind, what: _subtask_event(req, names, kind, what),
            time_limit_s=time_cut(req.state, limits.split_budget_s, limits.split_call_timeout_s), today=req.session.today,
            **_sizes(req)), time_cut(req.state, limits.split_budget_s))
    except asyncio.TimeoutError:
        result.fail("TIMEOUT", TASK_TOO_LONG)
    except Exception:  # noqa: BLE001 - the user gets a plain sentence, whatever broke
        result.fail("INTERNAL_ERROR", TASK_FAILED)
    result.buddy_results = [parts[s.id] for s in steps if s.id in parts]    # in the order of the plan
    if result.run is not None:
        _read_run(result, parts, limit)
    result.missing += gaps + [f"{p.name}: {gap}" for p in result.buddy_results if p.ok for gap in p.missing]
    result.sources += _unnumbered(s for p in result.buddy_results for s in p.sources)
    _set_labels(result, BuddyResult(buddy="", package=result.package), *result.buddy_results)
    result.notes += [] if reached else [NO_REGISTRY]
    result.route = await _record_split_route(req, [replace(s, id=names[s.id]) for s in steps])
    return True


def _read_run(result: TurnResult, parts: dict[str, BuddyResult], limit: int) -> None:
    """What a finished run comes to: the answer and its sources, what is missing, and what else has to be said."""
    records, answer = list(result.run.records.values()), result.run.answer
    done = [r for r in records if r.status == "done"]
    own = [p for p in result.buddy_results if p.ok and parse_data_class(p.data_class) > limit]
    result.answer = "\n\n".join([answer, *(f"## From {p.name}\n\n{p.text}" for p in own)])
    result.sources = prompts.cited(answer, prompts.item_sources(result.package))
    result.missing += [f"{r.title}: {_why(r, parts.get(r.id))}" for r in records if r.status != "done"]
    result.notes += [STRONGER.format(title=r.title) for r in done if r.stronger]
    result.with_general = bool(parts) and any(r.id not in parts for r in done)
    if not done and all(map(_failure, parts.values())):       # nobody did a part, and no buddy said anything either
        failed = next((r for r in records if r.status == "failed"), records[0])
        result.status, result.error_code = "failed", _failure_code(failed, parts.get(failed.id))


def _why(record: SubtaskRecord, part: Optional[BuddyResult]) -> str:
    """Why a subtask has no result, as the user is told: a buddy's own reason, also when no model may see it."""
    return reason_line(part) if part is not None and not part.ok else record.why


def _failure_code(record: SubtaskRecord, part: Optional[BuddyResult]) -> str:
    """The code for a subtask without a result: the buddy's own, or the one of what an agent's last call failed with."""
    if part is not None:
        return _failure(part) or "INTERNAL_ERROR"
    reasons = [record.why, *(attempt.error for attempt in reversed(record.attempts))]
    return next((NO_ANSWER[why][0] for why in reasons if why in NO_ANSWER), "UPSTREAM_INVALID")


def _sizes(req: _Request) -> dict[str, int]:
    """How much the agents of a split task may read and write on this model path: the splitter's own numbers,
    or less on a small window. A retry asks for twice the answer, so that has to fit too."""
    cfg, limits = req.cfg.retrieval, req.cfg.pipeline
    window = window_of(req.session.model, cfg)
    answers = int(window * cfg.answer_room)
    reading = window - answers - cfg.fixed_prompt_tokens
    return {"max_tokens": max(min(limits.worker_answer_tokens, answers // 2), 1),
            "context_budget_tokens": max(min(limits.worker_context_tokens, reading), 0),
            "review_budget_tokens": max(min(limits.review_tokens, reading - estimate_tokens(req.message)), 0)}


async def _usable_offers(req: _Request) -> tuple[dict[str, BuddyOffer], bool]:
    """The buddies this user may use, and whether the Registry could be reached at all."""
    if req.buddies is None:
        return {}, True
    try:
        offers, _ = read_offers(await within(lambda: req.buddies.offers(req.session),
                                             time_cut(req.state, req.cfg.superagent.lookup_timeout_s)))
        return {buddy: offer for buddy, offer in offers.items() if usable(offer, req.session)}, True
    except Exception:  # noqa: BLE001 - no Registry, no buddies; the task is still done by the agents
        return {}, False


async def _record_split_route(req: _Request, steps: list[ComposeStep]) -> RouteDecision:
    """Every choice of a buddy is logged, also when the manager made it. The first one stands as the chosen one, as in
    every row with several steps."""
    decision = RouteDecision(req.state.request_id, chosen=steps[0].buddy if steps else None,
                             method="composed" if steps else "general", steps=steps, note="split into subtasks")
    if req.buddies is not None:
        try:
            await within(lambda: req.buddies.record_route(decision.without_text()),
                         time_cut(req.state, req.cfg.superagent.lookup_timeout_s))
        except Exception:  # noqa: BLE001 - a log row that cannot be written never blocks the answer
            req.emit("route.not_recorded", {"request_id": req.state.request_id})
    return decision


def _subtask_event(req: _Request, names: dict[str, str], kind: str, what: Any) -> None:
    """The splitter's own events carry the task's text; pass on ids, labels and states only."""
    if kind in ("start", "end"):
        req.emit(f"subtask.{kind}", {"id": names[what.id], "status": what.status, "model": what.model,
                                     "tokens": what.tokens_in + what.tokens_out, "ms": what.latency_ms})


# --- finish -------------------------------------------------------------------------------------------------

async def _finish(req: _Request, result: TurnResult) -> None:
    """Collect cards, proposals, started jobs, hop rows and the notes that must be said."""
    result.calls = req.calls
    for part in result.buddy_results:
        result.proposals += part.proposals
        if part.envelope is not None and part.status in ("ok", "needs_input"):       # a question comes with its form
            result.cards += part.envelope.cards
        if part.envelope is not None and part.status == "job":
            result.jobs.append({"buddy": part.buddy, **_plain(part.envelope.job, JOB_FIELDS)})
    for source in result.sources:
        if source.get("stale"):
            result.notes.append(f"{source['cite']} is {prompts.STALE_NOTE}, so it may be out of date.")
    rules = req.cfg.retrieval
    needed = says_little(req.message, rules.back_words, rules.stopwords) or refers_to_past(req.message, rules.past_cues)
    if result.package is not None and result.package.history.left_out and needed:
        result.notes.append(TURNS_HELD_BACK)
    result.notes, result.missing = list(dict.fromkeys(result.notes)), list(dict.fromkeys(result.missing))
    result.hops = await _hop_rows(req)


def _plain(row: dict[str, Any], names: Iterable[str]) -> dict[str, Any]:
    """The named fields of something a tool gave, where they hold a plain value."""
    return {name: row[name] for name in names if isinstance(row.get(name), (str, int, float))}


async def _hop_rows(req: _Request) -> list[HopRecord]:
    """The Gateway's own rows, nested calls included, plus the hops that never went through it (Class A)."""
    rows: list[HopRecord] = []
    if req.buddies is not None and req.state.used:
        try:
            listed = await within(lambda: req.buddies.tool_calls(req.state.trace_id),
                                  time_cut(req.state, req.cfg.superagent.lookup_timeout_s))
            rows = [row for row in listed if isinstance(row, HopRecord)]
        except Exception:  # noqa: BLE001 - the audit rows live at the Gateway; ours are shown instead
            rows = []
    known, hops = {r.request_id for r in rows}, {h.request_id: h.hop for h in req.state.hops}

    def place(row: HopRecord) -> tuple[int, bool]:
        """In the order the hops were given out, and what a buddy called itself right behind that buddy."""
        return hops.get(row.request_id, hops.get(row.parent_request_id, len(hops) + 1)), row.request_id not in hops
    return sorted([*rows, *(h for h in req.state.hops if h.request_id not in known)], key=place)


def render_turn(result: TurnResult) -> str:
    """The whole turn as plain text, for a client that has no cards: the answer, then what it rests on."""
    blocks = [result.answer]
    if result.sources:
        blocks.append("Sources\n" + "\n".join(f"{'[%d] ' % s['n'] if s.get('n') else '- '}{s['label']}" for s in result.sources))
    if result.missing:
        blocks.append("Missing\n" + "\n".join(f"- {m}" for m in result.missing))
    if result.proposals:
        blocks.append("Proposed, not done\n" + "\n".join(f"- {p.get('summary') or p.get('action')}" for p in result.proposals))
    if result.notes:
        blocks.append("Notes\n" + "\n".join(f"- {n}" for n in result.notes))
    return "\n\n".join(b for b in blocks if b)
