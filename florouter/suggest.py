"""Ranked model suggestions: every pool model in the order the router would select it.

This answers "which models, in what order, and why" for a task type and difficulty,
without calling any model. It reads the same score table, hard rules and policy as
the live lookup, and orders eligible models with the same key, so rank 1 is exactly
the model the router would pick and rank 2 its runner-up. Nothing here is a list of
preferred models: the order comes from results.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from .config import Config
from .engine import Decision, is_unlisted_other, plan_for_label
from .features import RequestFeatures
from .policy import UNKNOWN_TASK, order_key
from .rules import apply_rules
from .score_table import ScoreRow, ScoreTable

# Why a model is not eligible, most fundamental first.
BLOCKED, NOT_SCORED, STALE, THIN, BELOW_BAR, ELIGIBLE = "blocked", "not_scored", "stale", "thin", "below_bar", "eligible"


def _status(row: Optional[ScoreRow], blocked_by: Optional[str], config: Config, task_type: str, now: datetime) -> str:
    policy = config.policy
    if blocked_by:
        return BLOCKED
    if row is None:
        return NOT_SCORED
    if now - row.tested_at > timedelta(days=policy.staleness_days):
        return STALE
    if row.n_items < policy.min_items:
        return THIN
    if row.pass_rate < policy.quality_bar_for(task_type):
        return BELOW_BAR
    return ELIGIBLE


def _reason(status: str, position: int, row: Optional[ScoreRow], blocked_by: Optional[str], config: Config, task_type: str) -> str:
    bar = config.policy.quality_bar_for(task_type)
    if status == BLOCKED:
        return f"Removed by hard rule '{blocked_by}'."
    if status == NOT_SCORED:
        return "No benchmark score for this task and difficulty, so it cannot be chosen."
    if status == STALE:
        return f"Score is older than the {config.policy.staleness_days:g}-day limit."
    if status == THIN:
        return f"Measured on {row.n_items} items; the policy needs at least {config.policy.min_items}."
    if status == BELOW_BAR:
        return f"Pass rate {row.pass_rate:.0%} is under the quality bar of {bar:.0%}."
    if config.policy.pick == "best":
        if position == 1:
            return "Highest pass rate among the models that clear the quality bar: the router's pick."
        if position == 2:
            return "Runner-up (ranked by pass rate, then cost), tried first if the pick fails."
        return "Clears the quality bar; ranked after the models above by pass rate, then cost."
    if position == 1:
        return "Cheapest model that clears the quality bar: the router's pick."
    if position == 2:
        return "Next cheapest that clears the bar: the runner-up, tried first if the pick fails."
    return "Clears the quality bar but costs more than the models above it."


def rank_models(
    table: ScoreTable,
    config: Config,
    task_type: str,
    difficulty: str,
    feats: Optional[RequestFeatures] = None,
    now: Optional[datetime] = None,
) -> dict[str, Any]:
    """Rank the whole pool for one task type and difficulty.

    Eligible models come first, in the lookup's own order (policy `pick`: cheapest
    then higher pass rate, or highest pass rate then cheaper; then faster). Models that miss the bar follow, closest to it first, then
    unscored ones, then models a hard rule removes.
    """
    now = now or datetime.now(timezone.utc)
    cell = table.cell(task_type, difficulty)
    entries: list[dict[str, Any]] = []
    for spec in config.pool.models:
        blocked_by = None
        if feats is not None:
            outcome = apply_rules(config.rules.rules, [spec], feats)
            blocked_by = None if outcome.allowed else outcome.blocked_by
        row = cell.get(spec.name)
        status = _status(row, blocked_by, config, task_type, now)
        entries.append({"spec": spec, "row": row, "blocked_by": blocked_by, "status": status})

    order = {ELIGIBLE: 0, BELOW_BAR: 1, THIN: 2, STALE: 3, NOT_SCORED: 4, BLOCKED: 5}

    def key(entry: dict[str, Any]) -> tuple:
        row: Optional[ScoreRow] = entry["row"]
        if entry["status"] == ELIGIBLE:
            return (0, *order_key(config.policy, row.cost_per_request_usd, row.pass_rate,
                                  row.latency_p50_ms, entry["spec"].name))
        rate = row.pass_rate if row is not None else -1.0
        return (order[entry["status"]], -rate, entry["spec"].name)

    entries.sort(key=key)
    suggestions = []
    for position, entry in enumerate(entries, 1):
        row, spec = entry["row"], entry["spec"]
        suggestions.append({
            "position": position,
            "model": spec.name,
            "status": entry["status"],
            "reason": _reason(entry["status"], position, row, entry["blocked_by"], config, task_type),
            "pass_rate": row.pass_rate if row else None,
            "n_items": row.n_items if row else None,
            "cost_per_request_usd": row.cost_per_request_usd if row else None,
            "latency_p50_ms": row.latency_p50_ms if row else None,
            "tested_at": row.tested_at.isoformat() if row else None,
            "tags": list(spec.tags),
            "blocked_by": entry["blocked_by"],
        })
    # The summary is what the engine itself would do for this label: same rules, bypass,
    # "other" route and default-model fallback (engine.plan_for_label).
    plan = plan_for_label(config, table, task_type, difficulty, feats)
    return {
        "task_type": task_type,
        "difficulty": difficulty,
        "quality_bar": config.policy.quality_bar_for(task_type),
        "default_model": config.policy.default_model,
        "cause": plan.cause,
        "pick": plan.model,
        "runner_up": plan.runner_up,
        "note": _note(plan, table, config, task_type),
        "suggestions": suggestions,
    }


def _note(plan: Decision, table: ScoreTable, config: Config, task_type: str) -> Optional[str]:
    """Why the pick is what it is, when it is not simply the first model in selection order."""
    policy = config.policy
    if plan.refused:
        return plan.refusal
    if plan.cause == "bypass":
        note = "Bypass is on, so the router sends every request to the default model."
    elif plan.cause == UNKNOWN_TASK and is_unlisted_other(task_type, policy):
        note = f"'{task_type}' fits no task type on the list, so the router would use the default model."
    elif plan.cause == "routed":
        if is_unlisted_other(task_type, policy):
            which = "strongest" if policy.pick == "best" else "cheapest"
            return (f"'{task_type}' fits no task type on the list: the pick is the {which} model whose mean "
                    "pass rate over every task at this difficulty meets the bar.")
        return None
    elif is_unlisted_other(task_type, policy):
        note = (f"'{task_type}' fits no task type on the list and no model's mean pass rate over every "
                "task meets the bar, so the router would use the default model.")
    elif table.empty:
        note = "The score table is empty, so the router would use the default model."
    elif task_type not in table.tasks:
        note = f"'{task_type}' is not in the score table, so the router would use the default model."
    else:
        note = "No model clears the quality bar here, so the router would use the default model."
    if "default_model_blocked_by_rule" in plan.details:
        note += f" A hard rule removes the default model for this request, so '{plan.model}' is used instead."
    return note
