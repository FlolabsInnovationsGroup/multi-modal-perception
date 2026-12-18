"""Policy lookup, pool freshness, config, pinning and bypass: FR-5, FR-17 to FR-21."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import yaml

from florouter.config import Policy
from florouter.policy import NO_PASSING_MODEL, OK, UNKNOWN_TASK, lookup
from florouter.score_table import ScoreRow, ScoreTable

from .conftest import CHEAP, LOCAL_SMALL, LOCAL_VISION, MID, POLICY, STRONG, score_rows

IMAGE = [{"type": "text", "text": "what is this"}, {"type": "image_url", "image_url": {"url": "data:,x"}}]


# --- FR-17: cheapest routable model that meets the quality bar ---------------

def test_fr17_picks_the_cheapest_model_that_meets_the_bar(h):
    h.labelled("summarise", "easy")
    assert h.sent()["model"] == CHEAP
    h.labelled("summarise", "hard")  # CHEAP scores 0.60 here, under the 0.85 bar
    assert h.sent()["model"] == MID
    h.labelled("code_review", "easy")  # CHEAP scores 0.80 here
    assert h.sent()["model"] == MID


def test_fr17_a_cheaper_model_under_the_bar_is_never_chosen_and_only_a_last_resort_fallback(h):
    h.labelled("summarise", "easy")
    # LOCAL_SMALL is the cheapest row in this cell but scores 0.70. It is the
    # weakest model overall, so it is the last entry of the outage chain (C1).
    assert h.sent()["model"] != LOCAL_SMALL and h.last_record()["runner_up"] != LOCAL_SMALL
    assert h.sent()["fallbacks"][-1] == LOCAL_SMALL


def test_no_passing_model_uses_the_default_model(h):
    response = h.labelled("code_review", "hard")  # best pass rate is 0.84
    assert response.status_code == 200
    assert h.sent()["model"] == STRONG
    # The default model gets the outage chain too (C2): allowed models, strongest first.
    assert h.sent()["fallbacks"] == [MID, LOCAL_VISION, CHEAP, LOCAL_SMALL]
    assert response.headers["x-florouter-cause"] == "no_passing_model"


def test_unknown_task_type_uses_the_default_model(h):
    response = h.labelled("extraction")  # on the task list, absent from the score table
    assert response.status_code == 200
    assert h.sent()["model"] == STRONG
    assert h.last_record()["cause"] == "unknown_task"


def test_app_label_without_difficulty_uses_the_configured_level(h):
    h.labelled("summarise", difficulty=None)
    record = h.last_record()
    assert record["difficulty"] == "hard" and record["chosen_model"] == MID
    h.set_policy(app_label_difficulty="easy")
    h.labelled("summarise", difficulty=None)
    assert h.last_record()["chosen_model"] == CHEAP


# --- FR-18: a runner-up, passed as a fallback ahead of the default -----------

def test_fr18_runner_up_is_the_next_cheapest_passing_model(h):
    h.labelled("summarise", "easy")
    record = h.last_record()
    assert record["chosen_model"] == CHEAP and record["runner_up"] == MID
    assert h.sent()["fallbacks"][:2] == [MID, STRONG]


def test_fr18_default_is_not_repeated_when_it_is_the_runner_up(h):
    h.labelled("summarise", "hard")
    assert h.last_record()["runner_up"] == STRONG
    assert h.sent()["fallbacks"] == [STRONG, LOCAL_VISION, CHEAP, LOCAL_SMALL]


# --- FR-5: routable only while its scores are newer than the staleness limit -

def test_fr5_model_with_stale_scores_is_not_routable(h):
    assert h.set_scores(score_rows(overrides={CHEAP: 31}))
    h.labelled("summarise", "easy")
    assert h.sent()["model"] == MID
    assert CHEAP not in h.sent()["fallbacks"]


def test_fr5_staleness_limit_is_config(h):
    assert h.set_scores(score_rows(overrides={CHEAP: 31}))
    h.set_policy(staleness_days=60)
    h.labelled("summarise", "easy")
    assert h.sent()["model"] == CHEAP


def test_fr5_all_scores_stale_means_the_default_model(h):
    assert h.set_scores(score_rows(age_days=45))
    response = h.labelled("summarise", "easy")
    assert response.status_code == 200
    assert h.sent()["model"] == STRONG
    assert h.last_record()["cause"] == "no_passing_model"


def test_fr5_model_without_scores_is_never_chosen(h):
    rows = [r for r in score_rows() if r["model"] != CHEAP]
    assert h.set_scores(rows)
    h.labelled("summarise", "easy")
    assert h.sent()["model"] == MID


# --- FR-19: quality bar, staleness, default and threshold are live config ----

def test_fr19_policy_file_edit_takes_effect_without_a_restart(h):
    h.labelled("summarise", "easy")
    assert h.sent()["model"] == CHEAP
    # Edit the file on disk only: no reload call, no restart.
    changed = dict(POLICY, quality_bar=0.93, default_model=MID, version="test-policy-2")
    (h.config_dir / "policy.yaml").write_text(yaml.safe_dump(changed), encoding="utf-8")
    h.labelled("summarise", "easy")  # CHEAP scores 0.90, now under the bar
    assert h.sent()["model"] == MID
    assert h.last_record()["config_versions"]["policy"] == "test-policy-2"
    h.labelled("code_review", "hard")  # no passing model: the new default model
    assert h.sent()["model"] == MID


def test_fr19_quality_bar_can_be_set_per_task_type(h):
    h.set_policy(quality_bar_overrides={"summarise": 0.96})
    h.labelled("summarise", "easy")
    assert h.sent()["model"] == STRONG
    h.labelled("code_review", "easy")  # still on the global bar
    assert h.sent()["model"] == MID


def test_fr19_invalid_policy_edit_keeps_the_last_good_config(h):
    (h.config_dir / "policy.yaml").write_text("quality_bar: [not, a, number]\n", encoding="utf-8")
    response = h.labelled("summarise", "easy")
    assert response.status_code == 200
    assert h.sent()["model"] == CHEAP
    assert h.state.alerts.counts["config_invalid"] == 1
    assert h.client.get("/ready").json()["config_error"] is not None


# --- FR-20: a conversation stays on its first routed model -------------------

def pinned(conversation: str = "conv-1", **meta) -> dict:
    return {"conversation_id": conversation, **meta}


def test_fr20_conversation_stays_on_its_first_routed_model(h):
    h.labelled("summarise", "easy", metadata=pinned())
    assert h.sent()["model"] == CHEAP and h.last_record()["cause"] == "routed"
    # A later turn that would route elsewhere on its own (code_review/easy -> MID).
    response = h.labelled("code_review", "easy", metadata=pinned())
    assert h.sent()["model"] == CHEAP
    assert response.headers["x-florouter-cause"] == "pinned"
    assert h.sent()["fallbacks"] == [MID, STRONG, LOCAL_VISION, LOCAL_SMALL]


def test_fr20_pinned_turn_skips_the_classifier(h):
    h.chat(metadata={"app": "flobrain", "conversation_id": "conv-2"})
    assert len(h.upstream.classifier_calls) == 1
    h.chat(metadata={"app": "flobrain", "conversation_id": "conv-2"})
    assert len(h.upstream.classifier_calls) == 1
    assert h.last_record()["cause"] == "pinned"


def test_fr20_pinned_model_blocked_by_a_hard_rule_is_rerouted_and_repinned(h):
    h.labelled("summarise", "easy", metadata=pinned())
    assert h.sent()["model"] == CHEAP
    # An image turn: CHEAP has no vision tag, so the pin cannot hold.
    h.labelled("summarise", "easy", content=IMAGE, metadata=pinned())
    record = h.last_record()
    assert h.sent()["model"] == MID
    assert record["cause"] == "routed" and "pinned_model_blocked_by_rule" in record["detail"]
    # The conversation is now pinned to the new model.
    h.labelled("summarise", "easy", metadata=pinned())
    assert h.sent()["model"] == MID and h.last_record()["cause"] == "pinned"


def test_fr20_conversations_and_apps_are_pinned_separately(h):
    h.labelled("summarise", "easy", metadata=pinned("conv-a"))
    h.labelled("summarise", "hard", metadata=pinned("conv-b"))
    assert h.sent()["model"] == MID and h.last_record()["cause"] == "routed"
    h.labelled("summarise", "hard", metadata={"app": "n8n", "conversation_id": "conv-a"}, key="key-n8n")
    assert h.sent()["model"] == MID and h.last_record()["cause"] == "routed"


def test_fr20_requests_without_a_conversation_id_are_not_pinned(h):
    h.labelled("summarise", "easy")
    h.labelled("summarise", "hard")
    assert h.sent()["model"] == MID
    assert len(h.state.pins) == 0


def test_fr20_default_model_fallbacks_do_not_pin(h):
    h.labelled("extraction", metadata=pinned("conv-x"))  # unknown_task -> default
    h.labelled("summarise", "easy", metadata=pinned("conv-x"))
    assert h.sent()["model"] == CHEAP and h.last_record()["cause"] == "routed"


# --- FR-21: one switch sends all traffic to the default model ----------------

def test_fr21_bypass_sends_all_traffic_to_the_default_model(h):
    h.set_policy(bypass=True)
    for task, difficulty in (("summarise", "easy"), ("code_review", "hard"), ("extraction", "easy")):
        response = h.labelled(task, difficulty)
        assert response.status_code == 200
        assert h.sent()["model"] == STRONG
        assert response.headers["x-florouter-cause"] == "bypass"
    h.chat()  # no label: bypass must not call the classifier either
    assert h.upstream.classifier_calls == []
    assert h.sent()["model"] == STRONG


def test_fr21_bypass_can_be_switched_off_again(h):
    h.set_policy(bypass=True)
    h.labelled()
    h.set_policy(bypass=False)
    h.labelled()
    assert h.sent()["model"] == CHEAP


def test_fr21_bypass_leaves_named_models_alone(h):
    h.set_policy(bypass=True)
    h.chat(model=MID)
    assert h.sent()["model"] == MID and h.last_record()["cause"] == "explicit"


# --- the lookup on its own ---------------------------------------------------

def _row(model, pass_rate, cost, *, age=1, p50=500, task="t", difficulty="easy") -> ScoreRow:
    return ScoreRow(task_type=task, difficulty=difficulty, model=model, pass_rate=pass_rate,
                    cost_per_request_usd=cost, latency_p50_ms=p50,
                    tested_at=datetime.now(timezone.utc) - timedelta(days=age))


def _policy(**changes) -> Policy:
    return Policy.model_validate({**POLICY, **changes})


def test_lookup_breaks_cost_ties_by_pass_rate_then_latency():
    table = ScoreTable.from_rows([_row("a", 0.90, 0.01), _row("b", 0.95, 0.01), _row("c", 0.95, 0.01, p50=100)])
    result = lookup(table, "t", "easy", ["a", "b", "c"], _policy())
    assert (result.reason, result.chosen, result.runner_up) == (OK, "c", "b")


def test_lookup_uses_the_newest_row_for_a_model():
    table = ScoreTable.from_rows([_row("a", 0.99, 0.01, age=10), _row("a", 0.50, 0.01, age=1), _row("b", 0.90, 0.02)])
    assert lookup(table, "t", "easy", ["a", "b"], _policy()).chosen == "b"


def test_lookup_only_considers_allowed_models():
    table = ScoreTable.from_rows([_row("a", 0.99, 0.01), _row("b", 0.90, 0.02)])
    result = lookup(table, "t", "easy", ["b"], _policy())
    assert (result.chosen, result.runner_up) == ("b", None)


def test_lookup_reasons():
    table = ScoreTable.from_rows([_row("a", 0.5, 0.01)])
    assert lookup(table, "other", "easy", ["a"], _policy()).reason == UNKNOWN_TASK
    assert lookup(table, "t", "easy", ["a"], _policy()).reason == NO_PASSING_MODEL
    assert lookup(table, "t", "hard", ["a"], _policy()).reason == NO_PASSING_MODEL
    empty = lookup(ScoreTable(), "t", "easy", ["a"], _policy())
    assert (empty.reason, empty.detail) == (NO_PASSING_MODEL, "score_table_unavailable")
