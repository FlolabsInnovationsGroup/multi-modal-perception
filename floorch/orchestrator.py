"""One orchestrated run: plan, execute, integrate, save."""
from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Optional, Sequence, Union

from .client import CallResult, Router
from .executor import Attempt, Budget, BuddyRunner, SubtaskRecord, run_plan
from .integrate import integrate
from .plan import MANAGER_MODE, MANAGER_TASK, Plan, make_plan
from .pool import ContextPool
from .verify import Check, describe, verify_and_repair

RUNS_DIR = Path(__file__).resolve().parents[1] / "demo" / "floorch_runs"


@dataclass
class RunResult:
    task: str
    mode: str
    plan: Plan
    records: dict[str, SubtaskRecord]
    manager_calls: list[CallResult]
    review_call: Optional[CallResult]
    answer: str
    seconds: float
    run_dir: Optional[Path] = None
    pool_dump: list[dict] = field(default_factory=list)
    checks: list[Check] = field(default_factory=list)

    def _control_calls(self) -> list[tuple[str, CallResult]]:
        calls = [("manager", c) for c in self.manager_calls]
        if self.review_call:
            calls.append(("integrator", self.review_call))
        return calls

    @property
    def calls(self) -> list[tuple[str, Union[CallResult, Attempt]]]:
        """(role, call) for every model call of the run, each try of an agent included."""
        return self._control_calls() + [("agent", a) for r in self.records.values() for a in r.attempts]

    @property
    def total_tokens(self) -> int:
        return sum(c.tokens_in + c.tokens_out for _, c in self.calls)

    @property
    def total_cost_usd(self) -> float:
        return sum(c.cost_usd or 0.0 for _, c in self.calls)

    def to_dict(self) -> dict:
        def call_dict(role: str, c: CallResult) -> dict:
            return {"role": role, "model": c.model, "cause": c.cause, "task_type": c.task_type,
                    "difficulty": c.difficulty, "tokens_in": c.tokens_in, "tokens_out": c.tokens_out,
                    "cost_usd": c.cost_usd, "latency_ms": c.latency_ms, "error": c.error}
        return {
            "task": self.task, "mode": self.mode, "seconds": round(self.seconds, 2),
            "total_tokens": self.total_tokens, "total_cost_usd": round(self.total_cost_usd, 6),
            "plan": self.plan.to_dict(),
            "manager": {"mode": MANAGER_MODE, "label": list(MANAGER_TASK)},
            "control_calls": [call_dict(role, c) for role, c in self._control_calls()],
            "subtasks": [r.to_dict() for r in self.records.values()],
            "checks": [c.__dict__ for c in self.checks],
        }


async def orchestrate(
    task: str, router: Router, *, mode: str = "balanced", max_subtasks: int = 8,
    budget_usd: Optional[float] = None, max_parallel: int = 4, context_budget_tokens: int = 8000,
    max_tokens: int = 4000, save: bool = True, runs_dir: Path = RUNS_DIR, on_event=None,
    verify: bool = True, repair_rounds: int = 1, plan: Optional[Plan] = None,
    memory_lines: Sequence[tuple[str, str]] = (), chat_lines: Sequence[tuple[str, str]] = (),
    buddy_runner: Optional[BuddyRunner] = None, time_limit_s: Optional[float] = None,
    review_budget_tokens: int = 6000, today: str = "",
) -> RunResult:
    """`plan`: one already made, so the manager is not asked again. `memory_lines`: recalled items as
    (id, line), of which each agent gets the closest. `chat_lines`: the last turns of the chat, for every agent.
    `buddy_runner`: runs the subtasks that belong to a buddy. `time_limit_s`: for the subtasks; what is finished by
    then is still put together. `review_budget_tokens`: what the integrator reads of the parts. `today`: the date,
    for the manager and the agents."""
    started = time.perf_counter()
    run_dir: Optional[Path] = None
    if save:
        slug = re.sub(r"[^a-z0-9]+", "-", task.lower())[:40].strip("-") or "task"
        run_dir = runs_dir / f"{datetime.now():%Y%m%d-%H%M%S}-{slug}"
        run_dir.mkdir(parents=True, exist_ok=True)
    # Recalled items and turns are personal, so a run that has any keeps its pool in memory only.
    pool = ContextPool(str(run_dir / "context.sqlite") if run_dir and not (memory_lines or chat_lines) else ":memory:")
    pool.set_goal(task)
    pool.add_memory(memory_lines, chat_lines)

    manager_calls: list[CallResult] = []
    if plan is None:
        plan, manager_calls = await make_plan(router, task, max_subtasks, today=today)
    pool.set_plan(plan.to_dict())
    for fact in plan.facts:
        pool.add_fact(fact, source="manager")
    if on_event:
        on_event("plan", plan)

    budget = Budget(usd=budget_usd)
    for call in manager_calls:
        budget.charge(call)
    records = await run_plan(plan, router, pool, mode=mode, budget=budget, max_parallel=max_parallel,
                             context_budget_tokens=context_budget_tokens, max_tokens=max_tokens,
                             on_event=on_event, buddy_runner=buddy_runner, time_limit_s=time_limit_s, today=today)
    checks: list[Check] = []
    if verify and plan.split:
        checks = await verify_and_repair(plan, records, pool, router, mode=mode, max_tokens=max_tokens,
                                         context_budget_tokens=context_budget_tokens, rounds=repair_rounds, today=today)
        if on_event:
            on_event("checks", checks)
    answer, review = await integrate(task, plan, records, pool, router, review_budget_tokens,
                                     describe(checks) if checks else "")

    result = RunResult(task, mode, plan, records, manager_calls, review, answer,
                       time.perf_counter() - started, run_dir, pool.dump(), checks)
    if run_dir:
        (run_dir / "run.json").write_text(json.dumps(result.to_dict(), indent=1), encoding="utf-8")
        (run_dir / "context_pool.json").write_text(json.dumps(result.pool_dump, indent=1), encoding="utf-8")
        (run_dir / "answer.md").write_text(answer, encoding="utf-8")
    pool.db.close()
    return result
