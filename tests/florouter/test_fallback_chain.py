"""Round 1, sections C and G: no dead end on the default model or an outage; no trust in a thin benchmark."""
from __future__ import annotations

from datetime import datetime, timezone

from florouter.config import Policy
from florouter.engine import fallback_chain
from florouter.policy import model_strength, trusted
from florouter.score_table import ScoreRow, ScoreTable

from .conftest import CHEAP, LOCAL_SMALL, LOCAL_VISION, MID, POLICY, STRONG, POOL, score_rows

IMAGE = [{"type": "text", "text": "what is this"}, {"type": "image_url", "image_url": {"url": "data:,x"}}]
LOCAL = {LOCAL_SMALL, LOCAL_VISION}
VISION = {MID, STRONG, LOCAL_VISION}


def sent_models(h) -> list[str]:
    sent = h.sent()
    return [sent["model"], *sent.get("fallbacks", [])]


# --- C1: runner-up, default, then the strongest allowed, up to max_fallbacks --

def test_c1_chain_is_runner_up_then_default_then_strongest_by_score(h):
    h.labelled("summarise", "easy")
    # Mean fresh pass rates: STRONG .945, MID .858, LOCAL_VISION .80, CHEAP .70, LOCAL_SMALL .55.
    assert sent_models(h) == [CHEAP, MID, STRONG, LOCAL_VISION, LOCAL_SMALL]


def test_c1_strength_comes_from_the_score_table_not_a_fixed_list(h):
    rows = score_rows()
    for row in rows:
        if row["model"] == LOCAL_SMALL:
            row["pass_rate"] = 0.999  # FloBrain now rates the local model best of all
    assert h.set_scores(rows)
    h.labelled("code_review", "easy")  # MID chosen, STRONG runner-up and default
    assert sent_models(h)[:3] == [MID, STRONG, LOCAL_SMALL]


def test_c1_max_fallbacks_caps_the_chain(h):
    h.set_policy(max_fallbacks=1)
    h.labelled("summarise", "easy")
    assert h.sent()["fallbacks"] == [MID]
    h.set_policy(max_fallbacks=0)
    h.labelled("summarise", "easy")
    assert "fallbacks" not in h.sent()


def test_c1_every_chain_entry_obeys_the_hard_rules_for_the_request(h):
    h.labelled(content=IMAGE)
    assert set(sent_models(h)) <= VISION
    h.labelled(metadata={"private": True})
    assert set(sent_models(h)) <= LOCAL
    h.labelled(content="word " * 9000)  # too long for the 8,000-token models
    assert CHEAP not in sent_models(h) and LOCAL_SMALL not in sent_models(h)


def test_c1_models_without_trusted_scores_are_never_fallbacks(h):
    assert h.set_scores(score_rows(overrides={LOCAL_VISION: 45}))  # stale
    h.labelled("summarise", "easy")
    assert LOCAL_VISION not in sent_models(h)


def test_c1_private_request_survives_its_chosen_and_runner_up_both_down(h):
    """RS-03: two local models down, another local model up."""
    h.upstream.failing_models = {LOCAL_VISION}
    response = h.labelled(metadata={"private": True})
    assert response.status_code == 200
    assert set(sent_models(h)) <= LOCAL
    assert h.last_record()["served_model"] == LOCAL_SMALL


# --- C2: the same chain when routing falls to the default model ----------------

def test_c2_default_model_outage_on_unknown_task_is_not_a_503(h):
    """RS-06: unknown task type with the default model down."""
    h.upstream.failing_models = {STRONG}
    response = h.labelled("extraction")
    assert response.status_code == 200
    record = h.last_record()
    assert record["cause"] == "unknown_task" and record["chosen_model"] == STRONG
    assert record["served_model"] == MID and record["fallback_used"] is True


def test_c2_default_model_outage_after_a_classifier_failure_is_not_a_503(h):
    h.upstream.classifier_down = True
    h.upstream.failing_models = {STRONG, MID}
    response = h.chat()
    assert response.status_code == 200
    assert h.last_record()["cause"] == "classifier_failed"
    assert h.last_record()["served_model"] == LOCAL_VISION


def test_c2_default_model_outage_with_no_passing_model_is_not_a_503(h):
    h.upstream.failing_models = {STRONG}
    response = h.labelled("code_review", "hard")
    assert response.status_code == 200 and h.last_record()["cause"] == "no_passing_model"


def test_c2_default_model_outage_under_bypass_is_not_a_503(h):
    """RP-15."""
    h.set_policy(bypass=True)
    h.upstream.failing_models = {STRONG}
    response = h.labelled()
    assert response.status_code == 200
    assert h.last_record()["cause"] == "bypass" and h.last_record()["served_model"] == MID


def test_c2_routing_error_path_also_gets_the_chain(h, monkeypatch):
    async def explode(*args, **kwargs):
        raise RuntimeError("bug in routing")

    monkeypatch.setattr(h.state.engine, "decide", explode)
    h.upstream.failing_models = {STRONG}
    response = h.labelled()
    assert response.status_code == 200 and h.last_record()["cause"] == "routing_error"


# --- C3: bypass obeys every hard rule ----------------------------------------

def test_c3_bypass_private_image_goes_to_a_local_vision_model(h):
    """RP-13: bypass used to skip the vision rule and pick a local model that cannot see."""
    h.set_policy(bypass=True)
    response = h.labelled(content=IMAGE, metadata={"private": True})
    assert response.status_code == 200
    assert sent_models(h) == [LOCAL_VISION]
    assert "vision_required" in h.last_record()["rule_hits"]


def test_c3_bypass_uses_the_strongest_allowed_model_when_the_default_cannot_take_it(h):
    h.set_policy(bypass=True, default_model=CHEAP)  # CHEAP has no vision
    h.labelled(content=IMAGE)
    record = h.last_record()
    assert record["chosen_model"] == STRONG  # strongest vision model by score, not MID by pool order
    assert "default_model_blocked_by_rule" in record["detail"]
    assert set(sent_models(h)) <= VISION


def test_c3_bypass_never_sends_a_request_bigger_than_the_window(h):
    """RP-14: the default model's window is too small for the request."""
    h.set_policy(bypass=True, default_model=MID)  # 32,000 tokens
    h.labelled(content="word " * 30_000)  # about 37,500 tokens
    assert sent_models(h) == [STRONG]
    h.labelled(content="word " * 200_000)  # too big for every model: refused by name
    assert h.last_record()["cause"] == "rule_refused"


# --- G: min_items -------------------------------------------------------------

def test_g_min_items_is_off_by_default(h):
    assert h.state.config_store.get().policy.min_items == 0
    h.labelled("summarise", "easy")
    assert h.sent()["model"] == CHEAP and h.last_record()["detail"] is None


def test_g_rows_on_too_few_items_are_not_routable(h):
    rows = score_rows()
    for row in rows:
        if row["model"] == CHEAP:
            row["n_items"] = 20
    assert h.set_scores(rows)
    h.set_policy(min_items=30)
    h.labelled("summarise", "easy")
    assert h.sent()["model"] == MID
    assert CHEAP not in sent_models(h)  # nor a fallback: it is not routable at all
    assert "min_items_removed_candidates" in h.last_record()["detail"]


def test_g_a_thin_benchmark_everywhere_means_the_default_model(h):
    h.set_policy(min_items=300)
    response = h.labelled("summarise", "easy")
    assert response.status_code == 200
    record = h.last_record()
    assert (record["cause"], record["chosen_model"]) == ("no_passing_model", STRONG)
    assert "min_items_removed_candidates" in record["detail"]
    assert "fallbacks" not in h.sent()  # no model has a trusted row, so none is a fallback


def test_g_detail_is_silent_when_min_items_removed_nothing_that_would_pass(h):
    rows = score_rows()
    for row in rows:
        if row["model"] == LOCAL_SMALL:
            row["n_items"] = 5  # thin, but under the bar in every cell anyway
    assert h.set_scores(rows)
    h.set_policy(min_items=30)
    h.labelled("summarise", "easy")
    assert h.last_record()["detail"] is None


# --- the pieces on their own ---------------------------------------------------

def _row(model, pass_rate, n_items=50, task="t", difficulty="easy") -> ScoreRow:
    return ScoreRow(task_type=task, difficulty=difficulty, model=model, pass_rate=pass_rate, n_items=n_items,
                    cost_per_request_usd=0.01, tested_at=datetime.now(timezone.utc))


def test_strength_is_the_mean_of_trusted_rows_only():
    policy = Policy.model_validate({**POLICY, "min_items": 10})
    table = ScoreTable.from_rows([_row("a", 0.9), _row("a", 0.5, difficulty="hard"), _row("b", 0.99, n_items=3)])
    assert model_strength(table, policy) == {"a": 0.7}
    assert trusted(_row("b", 0.99, n_items=10), policy, datetime.now(timezone.utc))


def test_chain_never_repeats_the_chosen_model_or_adds_one_outside_the_allowed_list():
    policy = Policy.model_validate(POLICY)
    names = [m["name"] for m in POOL["models"] if m["name"] != MID]
    strength = {CHEAP: 0.5, MID: 0.99, STRONG: 0.9, LOCAL_SMALL: 0.6}
    chain = fallback_chain(CHEAP, MID, names, policy, strength)
    assert chain == [STRONG, LOCAL_SMALL]  # MID is not allowed; LOCAL_VISION has no score
