"""Runs a plan: each subtask is one agent, routed by FloRouter.

Subtasks start as soon as everything they depend on has finished, so
independent ones run at the same time. Each agent gets only its slice of the
context pool. Its result and any FACT lines it writes go back into the pool: as
decisions that later agents follow, or, when the agent was shown reference data and
may repeat what stood there, as data.

An answer cut off by the output limit (finish_reason "length", or a code block
that never closes) counts as a failure, not a result. On failure an agent is
retried once with twice the output budget, then once with a stronger label
(difficulty raised to hard, then mode raised to max) and that larger budget. If it still fails,
the subtasks that depend on it are skipped and the integrator is told.
"""
from __future__ import annotations

import asyncio
import re
from dataclasses import asdict, dataclass, field
from typing import Any, Awaitable, Callable, Optional

from .client import CallResult, Router
from .contracts import CONTEXT_OPEN
from .plan import Plan, Subtask
from .pool import ContextPool, estimate_tokens
from .prompts import dated, system_for

WORKER_SYSTEM = """You are one agent in a team working on a larger task. Do only your own subtask,
completely, and nothing else. Other agents handle the other parts.
Follow the shared facts exactly. If you make a decision that later agents must follow
(a file name, a function signature, a data format), add it at the very end on its own
line starting with "FACT: ". Do not repeat facts you were given."""

# "FACT: x", also as a bullet or in bold ("- **FACT: x**"), which models often write.
FACT_RE = re.compile(r"^[ \t>*_-]*FACT:[*_ \t]*(.+?)[*_ \t]*$", re.MULTILINE)


@dataclass
class Budget:
    usd: Optional[float] = None
    spent_usd: float = 0.0
    tokens: int = 0

    def charge(self, call: CallResult) -> None:
        self.spent_usd += call.cost_usd or 0.0
        self.tokens += call.tokens_in + call.tokens_out

    @property
    def exhausted(self) -> bool:
        return self.usd is not None and self.spent_usd >= self.usd


@dataclass
class Attempt:
    mode: str
    task_type: Optional[str]
    difficulty: Optional[str]
    model: Optional[str]
    cause: Optional[str]
    tokens_in: int
    tokens_out: int
    cost_usd: Optional[float]
    latency_ms: int
    error: Optional[str]


@dataclass
class SubtaskRecord:
    id: str
    title: str
    task_type: Optional[str]
    difficulty: Optional[str]
    depends_on: list[str]
    status: str = "pending"            # done | failed | skipped | over_budget
    model: Optional[str] = None
    why: str = ""
    context_tokens: int = 0
    tokens_in: int = 0
    tokens_out: int = 0
    cost_usd: float = 0.0
    latency_ms: int = 0
    started_at: float = 0.0
    finished_at: float = 0.0
    stronger: bool = False             # only done after its label was raised, so by a stronger model than planned
    attempts: list[Attempt] = field(default_factory=list)

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class BuddyOutcome:
    """What the Super-Agent hands back for a subtask that a buddy did."""
    ok: bool
    text: str = ""        # what the other agents may see
    why: str = ""         # one plain line, which the other agents may see too: who answered, or why it did not


BuddyRunner = Callable[[Subtask], Awaitable[BuddyOutcome]]


async def run_with_buddy(sub: Subtask, rec: SubtaskRecord, pool: ContextPool, runner: Optional[BuddyRunner]) -> None:
    """One buddy subtask. The buddy gets the instruction and nothing from the pool: what other agents
    found may be above the data class it can see. Not retried here: the Gateway retries."""
    try:
        outcome = await runner(sub) if runner else BuddyOutcome(False, why="no buddy can be reached from this run")
    except Exception:  # noqa: BLE001 - one part failing must not stop the run; the raw error may hold text
        outcome = BuddyOutcome(False, why="the buddy failed with an internal error")
    rec.model, rec.why = sub.agent, outcome.why
    rec.status = "done" if outcome.ok else "failed"
    if outcome.ok:
        pool.add_result(sub.id, outcome.text, {"agent": sub.agent}, data=True)


def worker_messages(context: str, today: str = "") -> list[dict]:
    """What an agent is sent: its role, the date, and its slice of the pool."""
    return [{"role": "system", "content": system_for(dated(WORKER_SYSTEM, today), context)}, {"role": "user", "content": context}]


def keep_answer(pool: ContextPool, subtask_id: str, text: str, context: str, **meta: Any) -> None:
    """Put an agent's answer and its FACT lines into the pool. A line that it only quotes from its `context` is no
    decision. When the context held reference data, whatever the agent writes may come from there, in any wording:
    then all of it goes to the others as data too."""
    given, shown_data = " ".join(context.split()).casefold(), CONTEXT_OPEN in context
    facts = [f for f in FACT_RE.findall(text) if " ".join(f.split()).casefold() not in given]
    for fact in facts:
        pool.add_fact(fact, source=subtask_id, data=shown_data)
    pool.add_result(subtask_id, FACT_RE.sub("", text).strip(), {**meta, "facts": facts}, data=shown_data)


def escalation_ladder(sub: Subtask, mode: str) -> list[tuple[str, Optional[str], Optional[str]]]:
    """(mode, task_type, difficulty) for each try: as planned, again, then stronger."""
    steps = [(mode, sub.task_type, sub.difficulty), (mode, sub.task_type, sub.difficulty)]
    if sub.task_type and sub.difficulty != "hard":
        steps.append((mode, sub.task_type, "hard"))
    elif mode != "max":
        steps.append(("max", sub.task_type, sub.difficulty))
    return steps


MAX_TOKENS_CAP = 16000
OUT_OF_TIME = "there was no time left for it"


def cut_off(call: CallResult) -> Optional[str]:
    """Why an answer that came back is unusable because it was cut short, or None."""
    if call.finish_reason == "length":
        return "cut off at the output token limit"
    if call.text.count("```") % 2:
        return "a code block was never closed (answer cut short)"
    return None


def explain(suggestion: Optional[dict], served: Optional[str]) -> str:
    """One line on why FloRouter picked this model, from /v1/route/suggest."""
    if not suggestion:
        return ""
    rows = suggestion.get("suggestions") or []
    row = next((r for r in rows if r.get("model") == served), None)
    bar = suggestion.get("quality_bar")
    if row and row.get("pass_rate") is not None:
        return (f"FloBench pass rate {row['pass_rate']:.0%} on {suggestion.get('task_type')}/"
                f"{suggestion.get('difficulty')} (bar {bar:.0%}, {suggestion.get('mode')} mode); {row.get('reason', '')}")
    return f"router pick was {suggestion.get('pick')} ({suggestion.get('cause')})"


async def run_plan(
    plan: Plan,
    router: Router,
    pool: ContextPool,
    *,
    mode: str = "balanced",
    budget: Optional[Budget] = None,
    context_budget_tokens: int = 8000,
    max_tokens: int = 4000,
    max_parallel: int = 4,
    on_event=None,
    buddy_runner: Optional[BuddyRunner] = None,
    time_limit_s: Optional[float] = None,
    today: str = "",
) -> dict[str, SubtaskRecord]:
    """`time_limit_s`: when it is over, what is finished stays and the rest is recorded as failed. `today`: the
    date, which every agent is told."""
    budget = budget or Budget()
    records = {s.id: SubtaskRecord(s.id, s.title, s.task_type, s.difficulty, list(s.depends_on))
               for s in plan.subtasks}
    finished = {s.id: asyncio.Event() for s in plan.subtasks}
    gate = asyncio.Semaphore(max_parallel)
    loop = asyncio.get_running_loop()
    notify = on_event or (lambda *_: None)

    async def run_one(sub: Subtask) -> None:
        rec = records[sub.id]
        try:
            for dep in sub.depends_on:
                await finished[dep].wait()
            failed_deps = [d for d in sub.depends_on if records[d].status != "done"]
            if failed_deps:
                rec.status, rec.why = "skipped", f"depends on {', '.join(failed_deps)}, which did not finish"
                return
            async with gate:
                if budget.exhausted:
                    rec.status, rec.why = "over_budget", f"budget of ${budget.usd} used up before it started"
                    return
                if sub.agent:
                    rec.started_at = loop.time()
                    notify("start", rec)
                    await run_with_buddy(sub, rec, pool, buddy_runner)
                    rec.finished_at = loop.time()
                    rec.latency_ms = int((rec.finished_at - rec.started_at) * 1000)
                    return
                context = pool.build_context(sub.instruction, sub.depends_on, context_budget_tokens)
                rec.context_tokens = estimate_tokens(context)
                messages = worker_messages(context, today)
                rec.started_at = loop.time()
                notify("start", rec)
                for step, (step_mode, task_type, difficulty) in enumerate(escalation_ladder(sub, mode)):
                    step_tokens = max_tokens if step == 0 else min(max_tokens * 2, MAX_TOKENS_CAP)
                    call = await router.chat(messages, mode=step_mode, task_type=task_type,
                                             difficulty=difficulty, max_tokens=step_tokens)
                    if call.ok and cut_off(call):
                        call.error = cut_off(call)
                    budget.charge(call)
                    rec.attempts.append(Attempt(step_mode, task_type, difficulty, call.model, call.cause,
                                                call.tokens_in, call.tokens_out, call.cost_usd,
                                                call.latency_ms, call.error))
                    rec.tokens_in += call.tokens_in
                    rec.tokens_out += call.tokens_out
                    rec.cost_usd += call.cost_usd or 0.0
                    rec.latency_ms += call.latency_ms
                    if call.ok:
                        rec.model = call.model
                        rec.task_type = call.task_type or task_type
                        rec.difficulty = call.difficulty or difficulty
                        if rec.task_type and rec.difficulty:
                            rec.why = explain(await router.suggest(rec.task_type, rec.difficulty, step_mode), call.model)
                        rec.why = rec.why or f"FloRouter cause: {call.cause}"
                        rec.stronger = (step_mode, difficulty) != (mode, sub.difficulty)
                        keep_answer(pool, sub.id, call.text, context, model=call.model)
                        rec.status = "done"
                        break
                    if budget.exhausted:
                        break
                if rec.status != "done":
                    rec.status = "failed"
                    rec.why = f"failed after {len(rec.attempts)} tries: {rec.attempts[-1].error}"
                rec.finished_at = loop.time()
        except asyncio.CancelledError:
            if rec.status == "pending":
                rec.status, rec.why = "failed", OUT_OF_TIME
            raise
        finally:
            finished[sub.id].set()
            notify("end", rec)

    work = asyncio.gather(*(run_one(s) for s in plan.subtasks))
    if time_limit_s is None:
        await work
        return records
    try:
        await asyncio.wait_for(work, time_limit_s)
    except asyncio.TimeoutError:
        pass
    for rec in records.values():          # one that never got to start says so too
        if rec.status == "pending":
            rec.status, rec.why = "failed", OUT_OF_TIME
    return records
