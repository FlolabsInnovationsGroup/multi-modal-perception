"""Ranked model suggestions: the order must be the order the live lookup would pick."""
from __future__ import annotations

import pytest

from florouter.policy import lookup
from florouter.suggest import rank_models

from .conftest import CHEAP, LOCAL_SMALL, LOCAL_VISION, MID, STRONG

AUTH = {"authorization": "Bearer key-flobrain"}


def ask(h, **body):
    return h.client.post("/v1/route/suggest", json=body, headers=AUTH)


def test_ranking_orders_eligible_models_cheapest_first(h):
    data = ask(h, task_type="summarise", difficulty="easy").json()
    models = [s["model"] for s in data["suggestions"]]
    assert models[:4] == [CHEAP, MID, LOCAL_VISION, STRONG]
    assert (data["pick"], data["runner_up"]) == (CHEAP, MID)
    assert [s["position"] for s in data["suggestions"]] == list(range(1, 6))
    assert data["suggestions"][0]["reason"].startswith("Cheapest model that clears")


def test_models_under_the_bar_follow_and_say_why(h):
    data = ask(h, task_type="summarise", difficulty="easy").json()
    last = data["suggestions"][-1]
    assert last["model"] == LOCAL_SMALL and last["status"] == "below_bar"
    assert "under the quality bar" in last["reason"]


@pytest.mark.parametrize("task, difficulty", [("summarise", "easy"), ("summarise", "hard"), ("code_review", "easy"), ("code_review", "hard")])
def test_pick_and_runner_up_match_the_live_lookup(h, task, difficulty):
    config, table = h.state.config_store.get(), h.state.scores.table
    names = [m.name for m in config.pool.models]
    live = lookup(table, task, difficulty, names, config.policy)
    ranked = rank_models(table, config, task, difficulty)
    # With no passing model the engine falls back to the default model, and so does the summary.
    expected = (live.chosen, live.runner_up) if live.chosen else (config.policy.default_model, None)
    assert (ranked["pick"], ranked["runner_up"]) == expected


def test_hard_rules_move_models_to_the_end_with_the_rule_named(h):
    data = ask(h, task_type="summarise", difficulty="easy", metadata={"private": True}).json()
    by_model = {s["model"]: s for s in data["suggestions"]}
    assert data["pick"] == LOCAL_VISION
    assert by_model[STRONG]["status"] == "blocked" and by_model[STRONG]["blocked_by"] == "private_local_only"
    assert data["suggestions"][0]["model"] == LOCAL_VISION


def test_stale_and_thin_scores_are_explained(h):
    from .conftest import score_rows
    assert h.set_scores(score_rows(overrides={CHEAP: 45}))
    h.set_policy(min_items=60)
    data = ask(h, task_type="summarise", difficulty="easy").json()
    by_model = {s["model"]: s for s in data["suggestions"]}
    assert by_model[CHEAP]["status"] == "stale" and "30-day" in by_model[CHEAP]["reason"]
    assert by_model[MID]["status"] == "thin" and "at least 60" in by_model[MID]["reason"]
    assert data["pick"] == h.state.config_store.get().policy.default_model and "default model" in data["note"]


def test_unknown_task_still_lists_the_pool_with_a_note(h):
    data = ask(h, task_type="poetry").json()
    assert data["pick"] == h.state.config_store.get().policy.default_model
    assert "not in the score table" in data["note"]
    assert {s["status"] for s in data["suggestions"]} == {"not_scored"}


def test_difficulty_defaults_to_the_policy_level_and_task_is_normalised(h):
    data = ask(h, metadata={"task_type": " Summarise "}).json()
    assert data["task_type"] == "summarise" and data["difficulty"] == "hard"


def test_bad_requests_and_auth(h):
    assert ask(h).status_code == 400
    assert ask(h, task_type="summarise", difficulty="medium").status_code == 400
    assert h.client.post("/v1/route/suggest", json={"task_type": "summarise"}).status_code == 401
    assert h.upstream.chat_calls == [] and h.upstream.classifier_calls == []  # no model is called
