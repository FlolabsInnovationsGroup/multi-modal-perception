"""Policy lookup: the cheapest routable model that passes the quality bar (FR-17, FR-18).

With `pick: best` (the max mode) the lookup takes the highest pass rate among those
models instead, still after the hard rules, staleness and min_items checks.

The lookup reads FloBrain's scores. It is plain arithmetic over the score table,
so adding or removing a model needs only a FloBrain run and a config change
(NFR-11).

A score row counts only while it is fresh (FR-5) and, when `min_items` is set,
measured on enough items to mean something. Both checks run in one place,
`trusted`, so the lookup and the fallback ranking agree on what counts.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Optional

from .config import Policy
from .score_table import ScoreRow, ScoreTable

OK = "ok"
UNKNOWN_TASK = "unknown_task"
NO_PASSING_MODEL = "no_passing_model"


@dataclass(frozen=True)
class LookupResult:
    reason: str  # OK, UNKNOWN_TASK or NO_PASSING_MODEL
    chosen: Optional[str] = None
    runner_up: Optional[str] = None
    detail: Optional[str] = None  # comma-separated notes for the decision record


def trusted(row: ScoreRow, policy: Policy, now: datetime) -> bool:
    """A row the router may act on: fresh, and measured on at least min_items items."""
    return now - row.tested_at <= timedelta(days=policy.staleness_days) and row.n_items >= policy.min_items


def order_key(policy: Policy, cost: float, pass_rate: float, latency: float, model: str) -> tuple:
    """Selection order among models that clear the bar, per the policy's `pick`.

    cheapest: lowest cost, then higher pass rate. best: highest pass rate, then lower
    cost. Then the faster model, then the name, so the order is always total.
    """
    if policy.pick == "best":
        return (-pass_rate, cost, latency, model)
    return (cost, -pass_rate, latency, model)


def _passing(
    table: ScoreTable, task_type: str, difficulty: str, allowed: set[str], policy: Policy, now: datetime
) -> tuple[list[ScoreRow], bool]:
    """Rows in one cell that may be chosen, and whether min_items removed any that would pass."""
    limit = timedelta(days=policy.staleness_days)
    bar = policy.quality_bar_for(task_type)
    passing: list[ScoreRow] = []
    thin = False
    for model, row in table.cell(task_type, difficulty).items():
        if model not in allowed or now - row.tested_at > limit or row.pass_rate < bar:
            continue
        if row.n_items < policy.min_items:
            thin = True
            continue
        passing.append(row)
    return passing, thin


def lookup(
    table: ScoreTable,
    task_type: str,
    difficulty: str,
    allowed: list[str],
    policy: Policy,
    now: Optional[datetime] = None,
    alt_task_type: Optional[str] = None,
) -> LookupResult:
    """Pick the cheapest allowed model whose trusted pass rate meets the bar, plus a runner-up.

    `allowed` is what the hard rules left. With `alt_task_type` and
    `alt_task_rule: both`, the request plausibly belongs to either task, so the
    pick must pass the bar in both cells. If no model does, or the rule is
    `primary`, the primary task decides alone.
    """
    if table.empty:
        return LookupResult(NO_PASSING_MODEL, detail="score_table_unavailable")
    if task_type not in table.tasks:
        return LookupResult(UNKNOWN_TASK)

    now = now or datetime.now(timezone.utc)
    allowed_set = set(allowed)
    notes: list[str] = []

    passing, thin = _passing(table, task_type, difficulty, allowed_set, policy, now)
    if alt_task_type and alt_task_type != task_type:
        if policy.alt_task_rule == "primary":
            notes.append("alt_task_type_ignored")
        elif alt_task_type in table.tasks:
            alt_passing, alt_thin = _passing(table, alt_task_type, difficulty, allowed_set, policy, now)
            alt_models = {row.model for row in alt_passing}
            common = [row for row in passing if row.model in alt_models]
            if common:
                passing = common
                thin = thin or alt_thin
                notes.append("alt_task_type_applied")
            else:
                notes.append("alt_task_type_no_common_model")
        else:
            notes.append("alt_task_type_not_scored")
    if thin:
        notes.append("min_items_removed_candidates")
    detail = ",".join(notes) or None

    if not passing:
        return LookupResult(NO_PASSING_MODEL, detail=detail)

    # Cheapest first (ties: higher pass rate), or with pick "best" the highest pass rate
    # first (ties: cheaper). Then the faster model.
    passing.sort(key=lambda r: order_key(policy, r.cost_per_request_usd, r.pass_rate, r.latency_p50_ms, r.model))
    runner_up = passing[1].model if len(passing) > 1 else None
    return LookupResult(OK, chosen=passing[0].model, runner_up=runner_up, detail=detail)


def lookup_all_tasks(
    table: ScoreTable, difficulty: str, allowed: list[str], policy: Policy, now: Optional[datetime] = None
) -> LookupResult:
    """For a request that fits no task type: the cheapest model that is good at every task on average.

    A model qualifies when it has a trusted row in every scored task at this
    difficulty and its mean pass rate there meets the mean of those tasks' bars.
    Nothing is known about the task, so only a model that does well across the
    board is a safe pick; the difficulty label still decides how strong it must be.
    """
    if table.empty:
        return LookupResult(NO_PASSING_MODEL, detail="score_table_unavailable")
    now = now or datetime.now(timezone.utc)
    tasks = sorted(table.tasks)
    bar = sum(policy.quality_bar_for(task) for task in tasks) / len(tasks)
    candidates: list[tuple] = []
    for model in allowed:
        rows = [table.cell(task, difficulty).get(model) for task in tasks]
        if any(row is None or not trusted(row, policy, now) for row in rows):
            continue
        mean = sum(row.pass_rate for row in rows) / len(rows)
        if mean >= bar:
            cost = sum(row.cost_per_request_usd for row in rows) / len(rows)
            latency = sum(row.latency_p50_ms for row in rows) / len(rows)
            candidates.append(order_key(policy, cost, mean, latency, model))
    if not candidates:
        return LookupResult(NO_PASSING_MODEL, detail="task_other_no_all_round_model")
    candidates.sort()
    runner_up = candidates[1][-1] if len(candidates) > 1 else None
    return LookupResult(OK, chosen=candidates[0][-1], runner_up=runner_up, detail="task_other_routed_on_all_tasks")


def model_strength(table: ScoreTable, policy: Policy, now: Optional[datetime] = None) -> dict[str, float]:
    """Each model's mean pass rate over its trusted rows: how strong it is overall.

    Used to order fallbacks after the runner-up and the default model. Models
    with no trusted row are absent: they are not routable, so never a fallback.
    """
    now = now or datetime.now(timezone.utc)
    totals: dict[str, list[float]] = {}
    for cell in table.cells.values():
        for model, row in cell.items():
            if trusted(row, policy, now):
                totals.setdefault(model, []).append(row.pass_rate)
    return {model: sum(rates) / len(rates) for model, rates in totals.items()}


def strongest_first(names: list[str], strength: dict[str, float]) -> list[str]:
    """The scored models among `names`, strongest first. Ties keep pool order."""
    return sorted((n for n in names if n in strength), key=lambda n: -strength[n])
