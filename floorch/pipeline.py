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
from dataclasses import dataclass, field, replace
from typing import Any, Callable, Iterable, Optional

from . import prompts
from .client import CallResult, Router
from .contracts import (
    D0, BuddyOffer, BuddyPort, BuddyResult, ComposeStep, ContextPackage, Embedder, HopRecord, MemoryPort, RequestState,
    RouteDecision, Session, TurnResult, all_spaces, highest_class, keep_local, parse_data_class,
)
from .executor import BuddyOutcome, cut_off
from .memory.budget import MS_PER_S, answer_tokens, window_of
from .memory.orchestrator import build_context
from .orchestrator import orchestrate
from .plan import make_plan
from .pool import estimate_tokens
from .settings import DEFAULTS, Settings
from .superagent import USER_MESSAGES, compose_answer, route, run_buddy, run_steps, usable
from .superagent.compose import prepare_steps, reason_for_model, reason_line, run_step
from .superagent.routing import REGISTRY_DOWN, TIMED_OUT, time_cut, within
from .textutil import refers_to_past, says_little, words

GENERAL = "FloBrain"                 # the name of general chat's own part in a combined answer
CITE_RE = re.compile(r"\s*\[\d+\]")

# When a buddy picked by the router fails for one of these reasons, general chat still works (baseline
# 11.2). For the others (consent, access, a cap) the user has to act, so they are told that instead.
GENERAL_STILL_WORKS = frozenset({
    "TIMEOUT", "UNAVAILABLE", "UPSTREAM_INVALID", "INTERNAL_ERROR", "NOT_CONFIGURED", "RATE_LIMITED"})

EMPTY_MESSAGE = "There is no message to answer."
TOO_LONG = "This message is too long for the model in use. Shorten it, or attach the text as a file."
NO_MODEL = "FloBrain cannot write an answer right now, because the model service did not respond."
FOUND_ANYWAY = "This is what it found:"
FOUND_NOTHING = "It found nothing stored that matches the question either."
TASK_TOO_LONG = "This task took too long, so it was stopped. Try a smaller part of it."
TASK_FAILED = "Something went wrong while working on this task."
WENT_WRONG = "Something went wrong while answering. Please try again."
MODEL_GAVE_NOTHING = "the model service gave no answer"
TOO_BIG = "the text was too long for the model in use"
NO_REGISTRY = "The buddies could not be reached just now, so this was answered without them."
NO_SUCH_BUDDY = "This buddy was not found. It may not exist here, or you may not have access to it."
TURNS_HELD_BACK = "Some earlier turns of this chat were not shown to this model, because it is not cleared for them."
SHOWN_ONLY_TO_YOU = "(Answered. Its data class is above what the model may receive, so only the user is shown the text.)"


class _Steady:
    """The router as one request uses it. Every call has a time limit, a prompt that cannot fit the window
    of the model path is not sent, and a call that fails gives one plain reason: the raw error can hold the
    prompt, a host name or a provider's message, and the task splitter shows its reasons."""

    def __init__(self, inner: Router, limit_s: float, lookup_s: float, window: int) -> None:
        self.inner, self.limit_s, self.lookup_s, self.window = inner, limit_s, lookup_s, window

    async def chat(self, messages: list[dict], **kwargs: Any) -> CallResult:
        size = sum(estimate_tokens(str(m.get("content") or "")) for m in messages)
        if size + int(kwargs.get("max_tokens") or 0) > self.window:
            return CallResult(text="", error=TOO_BIG)
        try:
            call = await asyncio.wait_for(self.inner.chat(messages, **kwargs), self.limit_s)
        except Exception:  # noqa: BLE001 - whatever it raised, the caller handles a failed call
            return CallResult(text="", error=MODEL_GAVE_NOTHING)
        if not isinstance(call, CallResult):
            return CallResult(text="", error=MODEL_GAVE_NOTHING)
        return replace(call, error=MODEL_GAVE_NOTHING) if call.error else call

    async def suggest(self, task_type: str, difficulty: str, mode: str) -> Optional[dict]:
        try:
            return await asyncio.wait_for(self.inner.suggest(task_type, difficulty, mode), self.lookup_s)
        except Exception:  # noqa: BLE001 - only explains a choice, never needed for an answer
            return None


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
    on_event: Optional[Callable[[str, dict[str, Any]], None]] = None, debug: bool = False,
    clock: Callable[[], float] = time.monotonic,
) -> TurnResult:
    """Answer one message. `split`: None lets a long message be split into subtasks, True and False force it.
    `correction`: the buddy id (or "general") the user chose instead of the last routing decision.

    Store the answer with `result.data_class`, `.memory_spaces`, `.private`, `.buddy_id`, `.buddies` and `.asks_back`
    on its turn. They decide who may see it later as conversation, and where a follow-up goes. With `debug` an
    unexpected error is raised instead of being answered with a plain sentence."""
    cfg = settings or DEFAULTS
    started = clock()
    state = RequestState(request_id or uuid.uuid4().hex[:12], uuid.uuid4().hex, cfg.superagent.max_buddy_hops,
                         started + cfg.superagent.request_budget_s, clock)
    req = _Request(message, session, state, _steady(router, session, cfg, cfg.superagent.model_call_timeout_s),
                   _steady(router, session, cfg, cfg.pipeline.split_call_timeout_s), memory, buddies, embedder, cfg, mode,
                   _quiet(on_event), debug)
    result = TurnResult(state.request_id, state.trace_id, message)
    req.emit("request.start", {"request_id": state.request_id, "reader": session.reader, "words": len(words(message))})

    try:
        problem = _cannot_take(message, session, cfg)
        if problem:
            result.answer = problem
        elif not (_may_split(req, split, correction) and await _run_split(req, result)):
            await _route_and_run(req, result, correction)
        await _finish(req, result)
    except Exception as exc:  # noqa: BLE001 - one request must never take the chat down with it
        if debug:
            raise
        result.answer = result.answer or WENT_WRONG
        req.emit("request.failed", {"request_id": state.request_id, "error": type(exc).__name__})
    result.seconds = clock() - started
    req.emit("request.end", {"request_id": state.request_id, "path": result.path, "seconds": round(result.seconds, 3)})
    return result


def _quiet(on_event: Optional[Callable]) -> Callable[[str, dict[str, Any]], None]:
    """An event listener that fails must never break a request."""
    def emit(kind: str, payload: dict[str, Any]) -> None:
        if on_event is None:
            return
        try:
            on_event(kind, payload)
        except Exception:  # noqa: BLE001
            pass
    return emit


def _cannot_take(message: str, session: Session, cfg: Settings) -> Optional[str]:
    if not message.strip():
        return EMPTY_MESSAGE
    room = window_of(session.model, cfg.retrieval) * (1 - cfg.retrieval.answer_room) - cfg.retrieval.fixed_prompt_tokens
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
    if decision.note == REGISTRY_DOWN and not decision.chosen:
        result.notes.append(NO_REGISTRY)
    if decision.steps:
        await _run_composed(req, result, decision, offers)
    elif decision.chosen:
        await _run_one_buddy(req, result, decision, offers.get(decision.chosen))
    else:
        await _run_general(req, result, decision, offers)


async def _run_general(req: _Request, result: TurnResult, decision: RouteDecision, offers: dict[str, BuddyOffer]) -> None:
    part = await _general_part(req, req.message)
    result.path, result.package, result.answer = "general", part.package, part.text or part.user_message
    result.sources, result.missing = part.sources, list(part.missing)
    _set_labels(result, part)
    if decision.suggestion in offers:
        result.notes.append(f"{offers[decision.suggestion].manifest.name} may be able to help with this.")


async def _run_one_buddy(req: _Request, result: TurnResult, decision: RouteDecision, offer: Optional[BuddyOffer]) -> None:
    result.path = "buddy"
    if offer is None or not usable(offer, req.session):         # missing and not allowed are not told apart
        code = "UNAVAILABLE" if decision.note == REGISTRY_DOWN else "NOT_FOUND"
        part = BuddyResult(buddy=decision.chosen or "", status="failed", error_code=code,
                           user_message=NO_SUCH_BUDDY if code == "NOT_FOUND" else USER_MESSAGES[code])
    else:
        part = await run_buddy(offer, decision.ask or req.message, req.session, req.state, ask_class=decision.ask_class, **req.ports)
    req.calls += [(part.buddy, c) for c in part.calls]
    result.buddy_results = [part]
    picked = decision.method in ("intent", "confirmed")
    if part.status == "failed" and picked and part.error_code in GENERAL_STILL_WORKS:
        general = await _general_part(req, req.message)
        result.path, result.package, result.sources = "general", general.package, general.sources
        _set_labels(result, general)
        result.missing += [reason_line(part), *general.missing]
        result.answer = f"{part.name or part.buddy} was picked for this but did not answer. {part.user_message} " \
                        f"General chat answers instead.\n\n{general.text or general.user_message}"
        return
    result.answer = _text_of(part)
    result.package, result.sources = part.package, list(part.sources)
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
        result.package = general.package
        parts.append(general)
    for part in parts:                      # each part numbers its own sources, so the numbers mean nothing together
        part.text = CITE_RE.sub("", part.text)
    answer, call, missing = await compose_answer(req.message, parts, req.session, req.state, router=req.router,
                                                 settings=req.cfg, mode=req.mode)
    if call is not None:
        req.calls.append(("compose", call))
    result.path, result.answer, result.missing = "composed", answer, list(missing)
    result.sources = _unnumbered(s for p in parts for s in p.sources)
    _set_labels(result, *parts)


def _unnumbered(sources: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """Sources without their numbers, for an answer in which those numbers mean nothing."""
    return [{k: v for k, v in s.items() if k != "n"} for s in sources]


# --- general chat: memory, then a model -------------------------------------------------------------

async def _recall(req: _Request, ask: str, keep_s: float = 0.0) -> ContextPackage:
    session, cfg = req.session, req.cfg
    limit = time_cut(req.state, cfg.retrieval.time_budget_ms / MS_PER_S, cfg.superagent.answer_reserve_s + keep_s)
    return await build_context(ask, session.scope(), session.model, session.chat, memory=req.memory, router=req.router,
                               settings=cfg, plan_id=session.plan_id, request_id=req.state.request_id,
                               clock=req.state.clock, on_event=req.emit, debug=req.debug, time_limit_s=limit)


async def _general_part(req: _Request, ask: str, keep_s: float = 0.0) -> BuddyResult:
    """General chat's own part, in the shape of a buddy's result so that it can be combined with others.
    `keep_s` is the time the step after it needs."""
    package = await _recall(req, ask, keep_s)
    kind = req.session.chat.chat_kind if req.session.chat else "brain"
    question = ask if ask == req.message else prompts.one_part(ask, req.message)
    gaps = prompts.package_gaps(package)
    call = await _ask_model(req, prompts.answer_messages(question, package, chat_kind=kind, missing=gaps), keep_s)
    label = package.data_class
    part = BuddyResult(buddy="", name=GENERAL, klass="", package=package, sources=prompts.item_sources(package),
                       missing=gaps, data_class=D0 if label is None else label, memory_spaces=package.memory_spaces)
    if call.ok:
        part.text = call.text.strip()
        part.sources = prompts.cited(part.text, part.sources)
        if cut_off(call):
            part.text += "\n\n(The answer was cut off at the length limit.)"
    else:
        part.status, part.error_code = "failed", "TIMEOUT" if call.error == TIMED_OUT else "UNAVAILABLE"
        part.user_message = _without_a_model(package, gaps)
    return part


async def _ask_model(req: _Request, messages: list[dict], keep_s: float = 0.0) -> CallResult:
    """The answer itself: one FloRouter call, cut to the time that is left. FloRouter labels it and picks the model."""
    room = answer_tokens(req.session.model, req.cfg.retrieval, req.cfg.pipeline.answer_max_tokens)
    if req.router is None:
        call = CallResult(text="", error="UNAVAILABLE")
    else:
        try:
            call = await within(lambda: req.router.chat(messages, mode=req.mode, task_type=None, difficulty=None,
                                                        max_tokens=room),
                                time_cut(req.state, req.cfg.superagent.model_call_timeout_s, keep_s))
        except asyncio.TimeoutError:
            call = CallResult(text="", error=TIMED_OUT)
    req.calls.append(("answer", call))
    return call


def _without_a_model(package: ContextPackage, gaps: list[str]) -> str:
    """The model service is down: say so, and still hand over what the search found (guide p18). "Found
    nothing" is only said when everything could be read."""
    if not package.items:
        return NO_MODEL if gaps else f"{NO_MODEL} {FOUND_NOTHING}"
    return "\n".join([f"{NO_MODEL} {FOUND_ANYWAY}", *(prompts.item_line(n, i) for n, i in enumerate(package.items, 1))])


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
            [(b, o.manifest.name, o.manifest.summary) for b, o in offers.items()], min(req.state.hops_left, len(offers))),
            time_cut(req.state, req.cfg.superagent.model_call_timeout_s))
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
    steps = [ComposeStep(s.id, s.buddy, s.instruction) for s in plan.subtasks if s.buddy]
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

    try:
        result.run = await within(lambda: orchestrate(
            req.message, req.agents, mode=req.mode, plan=plan, memory_lines=prompts.memory_lines(result.package),
            buddy_runner=by_buddy, save=False, verify=False, on_event=lambda kind, what: _subtask_event(req, names, kind, what),
            time_limit_s=time_cut(req.state, limits.split_budget_s, limits.split_call_timeout_s), **_sizes(req)),
            time_cut(req.state, limits.split_budget_s))
    except asyncio.TimeoutError:
        result.answer = TASK_TOO_LONG
    except Exception:  # noqa: BLE001 - the user gets a plain sentence, whatever broke
        result.answer = TASK_FAILED
    result.buddy_results = [parts[s.id] for s in steps if s.id in parts]    # in the order of the plan
    if result.run is not None:
        own = [p for p in result.buddy_results if p.ok and parse_data_class(p.data_class) > limit]
        result.answer = "\n\n".join([result.run.answer, *(f"## From {p.name}\n\n{p.text}" for p in own)])
        result.missing = [f"{r.title}: {_why(r, parts.get(r.id))}" for r in result.run.records.values() if r.status != "done"]
        result.sources = prompts.cited(result.run.answer, prompts.item_sources(result.package))
    result.missing += gaps + [f"{p.name}: {gap}" for p in result.buddy_results if p.ok for gap in p.missing]
    result.sources += _unnumbered(s for p in result.buddy_results for s in p.sources)
    _set_labels(result, BuddyResult(buddy="", package=result.package), *result.buddy_results)
    result.notes += [] if reached else [NO_REGISTRY]
    result.route = await _record_split_route(req, [replace(s, id=names[s.id]) for s in steps])
    return True


def _why(record: Any, part: Optional[BuddyResult]) -> str:
    """Why a subtask has no result, as the user is told: a buddy's own reason, also when no model may see it."""
    return reason_line(part) if part is not None and not part.ok else record.why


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
        offers = await within(lambda: req.buddies.offers(req.session),
                              time_cut(req.state, req.cfg.superagent.lookup_timeout_s))
        return {o.manifest.id: o for o in offers if usable(o, req.session)}, True
    except Exception:  # noqa: BLE001 - no Registry, no buddies; the task is still done by the agents
        return {}, False


async def _record_split_route(req: _Request, steps: list[ComposeStep]) -> RouteDecision:
    """Every choice of a buddy is logged, also when the manager made it."""
    decision = RouteDecision(req.state.request_id, method="composed" if steps else "general", steps=steps,
                             note="split into subtasks")
    if req.buddies is not None:
        try:
            await within(lambda: req.buddies.record_route(decision),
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
    """Collect cards, proposals, hop rows and the notes that must be said."""
    result.calls = req.calls
    for part in result.buddy_results:
        result.proposals += part.proposals
        result.cards += part.envelope.cards if part.envelope and part.ok else []
    for source in result.sources:
        if source.get("stale"):
            result.notes.append(f"{source['cite']} is {prompts.STALE_NOTE}, so it may be out of date.")
    rules = req.cfg.retrieval
    needed = says_little(req.message, rules.back_words, rules.stopwords) or refers_to_past(req.message, rules.past_cues)
    if result.package is not None and result.package.history.left_out and needed:
        result.notes.append(TURNS_HELD_BACK)
    result.notes, result.missing = list(dict.fromkeys(result.notes)), list(dict.fromkeys(result.missing))
    result.hops = await _hop_rows(req)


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
    known = {r.request_id for r in rows}
    return sorted([*rows, *(h for h in req.state.hops if h.request_id not in known)], key=lambda r: r.request_id)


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
