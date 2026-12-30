"""Composes several buddies for one question (baseline 24.1, way 1; Buddies Working Together p2).

Neither buddy knows the other: the Super-Agent calls each one for its part and writes one answer.
`run_steps` gives out the hops first, in a fixed order (one for each step, then the interfaces
each Class A step requires), and only then lets the steps run side by side, each cut to the time
the request has left minus what is kept back to write the answer. One step failing never stops
another (fail small, 25.1).

`compose_answer` then writes one answer. When no part or only one part worked, no model is called.
With several, the model words the parts it may see; a part above the model path never goes into
the prompt and is added as it is. The written answer is checked (figures.py): a figure that the parts do
not hold, or not with that unit, means the answer is dropped and the parts are shown as they are, under
the buddies' names.

Only ids and summaries cross between buddies (24.3): `handoff_summary` is that crossing.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping, Optional, Sequence

from .. import prompts
from ..contracts import (
    BuddyOffer, BuddyPort, BuddyResult, CallResult, ComposeStep, HopLimitReached, MemoryPort, RequestState, Router,
    Session, keep_local, parse_data_class,
)
from ..memory.budget import answer_tokens, window_of
from ..tokens import estimate_tokens, trim_to_tokens
from ..settings import DEFAULTS, Settings
from .figures import made_up
from .routing import OnEvent, ask_model, emit, time_cut
from .runner import (
    HOP_LIMIT_MESSAGE, USER_MESSAGES, Need, Window, failed, refusal, reserve_needs, resolve_needs, run_reserved,
)

__all__ = ["handoff_summary", "prepare_steps", "run_step", "run_steps", "reason_line", "reason_for_model",
           "compose_answer"]

NO_PARTS = "No buddy was asked."
NO_ANSWER = "It gave no answer."


# --- what crosses between buddies ---------------------------------------------------------------------

def handoff_summary(result: BuddyResult, settings: Optional[Settings] = None) -> str:
    """What one buddy's answer may hand to another: its summary, cut to `handoff_tokens`, and the
    ids of its evidence. Never cards, raw records or anything from an answer that is not `ok`."""
    if not isinstance(result, BuddyResult) or not result.ok or not isinstance(result.text, str):
        return ""
    text = " ".join(result.text.split())
    if not text:
        return ""
    evidence = result.envelope.evidence if result.envelope is not None else []
    refs = [row["ref"] for row in evidence
            if isinstance(row, dict) and isinstance(row.get("ref"), str) and row["ref"] and not _has_space(row["ref"])]
    summary = f"{text} (evidence: {', '.join(refs)})" if refs else text
    return trim_to_tokens(summary, (settings or DEFAULTS).superagent.handoff_tokens)


def _has_space(ref: str) -> bool:
    """An evidence reference is an id. One with spaces in it is text, and text does not cross as an id."""
    return len(ref.split()) != 1 or ref != ref.strip()


# --- running the steps -----------------------------------------------------------------------------------

@dataclass
class Step:
    """One step with what was given out for it before anything started."""
    step: Any
    offer: Optional[BuddyOffer] = None
    hop: Optional[int] = None
    needs: list[Need] = field(default_factory=list)
    result: Optional[BuddyResult] = None       # set when the step cannot run


async def run_steps(steps: Sequence[ComposeStep], offers: Mapping[str, BuddyOffer], session: Session,
                    state: RequestState, *, buddies: Optional[BuddyPort], router: Optional[Router],
                    memory: Optional[MemoryPort], settings: Optional[Settings] = None, mode: str = "balanced",
                    on_event: OnEvent = None,
                    context_builder: Optional[Callable[..., Any]] = None) -> list[BuddyResult]:
    """Run the steps side by side and return one result for each, in the order of the steps. A step
    that cannot run (no hop left, buddy not offered, not allowed) is a failed result with its plain
    reason. Never raises."""
    settings = settings or DEFAULTS
    started = state.clock()
    planned = await prepare_steps(steps, offers, session, state, buddies=buddies, router=router, settings=settings)
    gate = asyncio.Semaphore(max(settings.superagent.compose_max_parallel, 1))

    async def run_one(ready: Step) -> BuddyResult:
        async with gate:
            return await run_step(ready, session, state, buddies=buddies, router=router, memory=memory,
                                  settings=settings, mode=mode, on_event=on_event, context_builder=context_builder)

    results = list(await asyncio.gather(*(run_one(p) for p in planned)))
    emit(on_event, "compose", {"request_id": state.request_id, "steps": len(results),
                               "ok": sum(1 for r in results if r.ok), "ran": sum(1 for p in planned if p.result is None),
                               "hops_used": state.used, "ms": int((state.clock() - started) * 1000)})
    return results


async def prepare_steps(steps: Sequence[ComposeStep], offers: Mapping[str, BuddyOffer], session: Session,
                        state: RequestState, *, buddies: Optional[BuddyPort], router: Optional[Router],
                        settings: Settings) -> list[Step]:
    """Give out every hop before anything runs, in the order of the steps: one for each step, then the
    interfaces each Class A step requires. So the same request always gives the same hops to the same calls."""
    planned = [_reserve(step, offers, session, state) for step in (steps if isinstance(steps, (list, tuple)) else ())]
    ready = [p for p in planned if p.result is None]
    lookups = Window.open(state, settings.superagent, settings.superagent.answer_reserve_s)
    found = await asyncio.gather(*(resolve_needs(p.offer, session, buddies=buddies, router=router,
                                                 cfg=settings.superagent, window=lookups, offers=offers) for p in ready))
    for plan, needs in zip(ready, found):
        plan.needs = needs
        reserve_needs(needs, state)
    return planned


async def run_step(ready: Step, session: Session, state: RequestState, *, buddies: Optional[BuddyPort],
                   router: Optional[Router], memory: Optional[MemoryPort], settings: Settings, mode: str = "balanced",
                   on_event: OnEvent = None, context_builder: Optional[Callable[..., Any]] = None) -> BuddyResult:
    """Run one prepared step. Never raises."""
    if ready.result is not None:
        return ready.result
    cfg = settings.superagent
    return await run_reserved(
        ready.offer, ready.step.ask, session, state, hop=ready.hop, needs=ready.needs,
        window=Window.open(state, cfg, cfg.answer_reserve_s), buddies=buddies, router=router, memory=memory,
        settings=settings, mode=mode, on_event=on_event, context_builder=context_builder, follows=ready.step.follows)


def _reserve(step: Any, offers: Mapping[str, BuddyOffer], session: Session, state: RequestState) -> Step:
    """Take the step's hop now, in order, or say plainly why the step cannot run."""
    plan = Step(step)
    if not isinstance(step, ComposeStep) or not isinstance(step.buddy, str):
        plan.result = failed(None, "INVALID_INPUT")
        return plan
    plan.offer = offers.get(step.buddy) if isinstance(offers, Mapping) else None
    if plan.offer is None:
        plan.result = BuddyResult(buddy=step.buddy, name=step.buddy, klass="", status="failed",
                                  error_code="NOT_CONFIGURED", user_message=USER_MESSAGES["NOT_CONFIGURED"])
        return plan
    plan.result = refusal(plan.offer, step.ask, session)
    if plan.result is None:
        try:
            plan.hop = state.take_hop()
        except HopLimitReached:
            plan.result = failed(plan.offer, "RATE_LIMITED", HOP_LIMIT_MESSAGE)
    return plan


# --- one answer from the parts -------------------------------------------------------------------------

async def compose_answer(message: str, results: Sequence[BuddyResult], session: Session, state: RequestState, *,
                         router: Optional[Router], settings: Optional[Settings] = None,
                         mode: str = "balanced") -> tuple[str, Optional[CallResult], list[str]]:
    """One answer from the buddies' parts. Returns the answer, the model call if one was made, and
    what is missing, each as a plain line."""
    settings = settings or DEFAULTS
    message = message if isinstance(message, str) else ""
    results = [r for r in (results if isinstance(results, (list, tuple)) else ()) if isinstance(r, BuddyResult)]
    limit = parse_data_class(session.model.max_data_class)
    gaps = _gaps(results, limit)
    missing = [line for line, _ in gaps]
    worked = [r for r in results if _worked(r)]
    if not worked:
        reasons = [reason_line(r) for r in results]
        return "\n".join(dict.fromkeys(reasons)) or NO_PARTS, None, missing
    if len(worked) == 1:
        return worked[0].text, None, missing
    seen = [r for r in worked if parse_data_class(r.data_class) <= limit]
    held_back = [r for r in worked if parse_data_class(r.data_class) > limit]
    written, call = None, None
    if len(seen) > 1:
        written, call = await _write(message, seen, [shown for _, shown in gaps], session, state, router, settings, mode)
    if written is None:
        return "\n\n".join(_under_name(r) for r in worked), call, missing
    return "\n\n".join([written, *(_under_name(r) for r in held_back)]), call, missing


def _worked(result: BuddyResult) -> bool:
    return result.ok and isinstance(result.text, str) and bool(result.text.strip())


def _label(result: BuddyResult) -> str:
    return result.name or result.buddy or "A buddy"


def _under_name(result: BuddyResult) -> str:
    return f"{_label(result)}:\n{result.text.strip()}"


def reason_line(result: BuddyResult) -> str:
    """Why a buddy gave no answer, as the user is told. Never the raw error."""
    return f"{_label(result)}: {result.user_message or USER_MESSAGES.get(result.error_code or '', NO_ANSWER)}"


def _readable(result: BuddyResult, limit: int) -> bool:
    """May a model on this path read this result's own words? What a failure says is FloOrch's own
    sentence, unless it quotes a tool. Any other text is the buddy's, whatever its status, and carries the
    buddy's label."""
    return result.status == "failed" and not result.quoted or parse_data_class(result.data_class) <= limit


def reason_for_model(result: BuddyResult, limit: int) -> str:
    """Why a buddy gave no answer, as a model on this path may be told it."""
    return reason_line(result) if _readable(result, limit) else f"{_label(result)}: {NO_ANSWER}"


def _gaps(results: Sequence[BuddyResult], limit: int) -> list[tuple[str, str]]:
    """What is missing: (the line for the user, the line a model may see, '' for none). The two
    differ only for a buddy whose text is above the model path: if it gave no answer the model gets
    that plain fact, and if it did, its part is shown as it is and the model is told nothing."""
    gaps: dict[str, str] = {}
    for result in results:
        promptable = _readable(result, limit)
        hidden = "" if _worked(result) else f"{_label(result)}: {NO_ANSWER}"
        lines = [] if _worked(result) else [reason_line(result)]
        lines += [f"{_label(result)}: {gap}" for gap in result.missing if isinstance(gap, str)]
        for line in lines:
            gaps.setdefault(line, line if promptable else hidden)
    return list(gaps.items())


async def _write(message: str, parts: Sequence[BuddyResult], gaps: Sequence[str], session: Session,
                 state: RequestState, router: Optional[Router],
                 settings: Settings, mode: str) -> tuple[Optional[str], Optional[CallResult]]:
    """One model call that words the parts. Returns the text only if it can be trusted: the call
    worked, was not cut off, and holds no number of its own."""
    cfg, retrieval = settings.superagent, settings.retrieval
    gaps = [gap for gap in dict.fromkeys(gaps) if gap]
    room = answer_tokens(session.model, retrieval, cfg.answer_max_tokens)
    today = session.today
    frame = sum(estimate_tokens(m["content"]) for m in prompts.compose_messages(message, [(_label(r), "") for r in parts], gaps, today))
    share = min(cfg.compose_part_tokens, (window_of(session.model, retrieval) - room - frame) // len(parts))
    if share < min(cfg.handoff_tokens, max(estimate_tokens(r.text) for r in parts)):       # too little to write from
        return None, None
    named = [(_label(r), trim_to_tokens(r.text.strip(), share)) for r in parts]
    call, code = await ask_model(
        keep_local(router, session.model), prompts.compose_messages(message, named, gaps, today), mode=mode,
        task_type=None, difficulty=None, max_tokens=room,
        timeout_s=time_cut(state, cfg.model_call_timeout_s))
    if code is not None or call.finish_reason == "length":
        return None, call
    given = [*gaps, *(text for part in named for text in part)]        # what the model was shown, and no more
    written = call.text.strip()
    return (None if made_up(written, given, cfg.units, (*retrieval.stopwords, *cfg.after_numbers), message) else written), call
