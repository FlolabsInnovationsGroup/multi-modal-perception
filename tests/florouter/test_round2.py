"""Round 2 fixes: routing a request that fits no task type, and the rubric's task-type rule."""
from __future__ import annotations

from florouter.classifier import build_rubric
from florouter.config import Policy

from .conftest import CHEAP, MID, POLICY, STRONG, score_rows


def _other(h, difficulty: str = "easy", **meta):
    h.upstream.classifier_reply = f'{{"task_type": "other", "difficulty": "{difficulty}", "confidence": 0.9}}'
    return h.chat(f"asdf qwer zxcv {difficulty}", metadata={"app": "flobrain", **meta})


def test_other_goes_to_the_default_model_by_default(h):
    _other(h)
    assert h.last_record()["cause"] == "unknown_task"
    assert h.sent()["model"] == STRONG


def test_other_routes_to_the_cheapest_all_round_model_at_its_difficulty(h):
    h.set_policy(other_task_route="all_tasks")
    # Scored tasks: summarise, code_review. Easy means: CHEAP 0.85, MID 0.925, STRONG 0.985.
    _other(h, "easy")
    record = h.last_record()
    assert record["cause"] == "routed" and h.sent()["model"] == CHEAP
    assert record["runner_up"] == MID
    assert "task_other_routed_on_all_tasks" in record["detail"]
    # Hard means: CHEAP 0.55, MID 0.79, STRONG 0.905: only STRONG is good at everything.
    _other(h, "hard")
    assert h.sent()["model"] == STRONG


def test_other_all_tasks_needs_a_score_in_every_task(h):
    h.set_policy(other_task_route="all_tasks")
    rows = [r for r in score_rows() if not (r["model"] == CHEAP and r["task_type"] == "code_review")]
    assert h.set_scores(rows)
    _other(h, "easy")  # CHEAP has no code_review score, so it is not known to be good at everything
    assert h.sent()["model"] == MID


def test_other_all_tasks_with_no_qualifying_model_uses_the_default(h):
    h.set_policy(other_task_route="all_tasks", quality_bar=0.99)
    _other(h, "hard")
    record = h.last_record()
    assert record["cause"] == "no_passing_model"
    assert "task_other_no_all_round_model" in record["detail"]
    assert h.sent()["model"] == STRONG


def test_other_all_tasks_uses_the_mean_bar(h):
    # Raising one task's bar raises the mean bar: CHEAP (mean 0.85) no longer qualifies.
    h.set_policy(other_task_route="all_tasks", quality_bar_overrides={"code_review": 0.95})
    _other(h, "easy")
    assert h.sent()["model"] == MID


def test_rubric_separates_task_type_from_difficulty():
    rubric = build_rubric(Policy.model_validate(POLICY))
    assert "by the kind of output the user wants back" in rubric
    assert "more demanding" not in rubric  # the second task type no longer pulls the label up
