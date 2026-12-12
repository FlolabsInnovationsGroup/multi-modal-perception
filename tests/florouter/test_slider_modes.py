"""The Eco | Normal | Max slider, top-N suggestions for a typed prompt, and the /ui page."""
from __future__ import annotations

from datetime import datetime, timezone

import pytest

from florouter.policy import lookup
from florouter.score_table import ScoreRow, ScoreTable

from .conftest import CHEAP, LOCAL_SMALL, LOCAL_VISION, MID, STRONG

AUTH = {"authorization": "Bearer key-flobrain"}
MODES = {"balanced": {}, "eco": {"quality_bar": 0.75}, "max": {"pick": "best"}}


@pytest.fixture
def hm(h):
    h.set_policy(mode="balanced", modes=MODES, mode_aliases={"normal": "balanced"})
    return h


def ask(h, **body):
    return h.client.post("/v1/route/suggest", json=body, headers=AUTH)


# --- max mode: the best model for the cell ---

def test_max_mode_routes_to_the_highest_pass_rate(hm):
    hm.labelled("summarise", "easy", metadata={"mode": "max"})
    assert hm.sent()["model"] == STRONG  # 0.99, the most expensive
    assert hm.sent()["fallbacks"][0] == MID  # runner-up: next highest pass rate (0.95)
    assert hm.last_record()["mode"] == "max"


def test_normal_is_an_alias_of_balanced(hm):
    hm.labelled("summarise", "easy", metadata={"mode": "Normal"})
    assert hm.sent()["model"] == CHEAP
    assert hm.last_record()["mode"] == "balanced"


def test_max_mode_still_respects_hard_rules(hm):
    hm.labelled("summarise", "easy", metadata={"mode": "max", "private": True})
    assert hm.sent()["model"] == LOCAL_VISION  # the only local model that clears the bar
    assert STRONG not in hm.sent().get("fallbacks", [])


def test_best_pick_breaks_ties_on_cost():
    now = datetime.now(timezone.utc)

    def row(model, rate, cost):
        return ScoreRow(task_type="qa", difficulty="easy", model=model, pass_rate=rate, n_items=50,
                        cost_per_request_usd=cost, tested_at=now)

    from .test_modes import _policy
    table = ScoreTable.from_rows([row(STRONG, 0.95, 0.02), row(MID, 0.95, 0.005), row(CHEAP, 0.90, 0.001)])
    best = _policy(quality_bar_overrides={}).model_copy(update={"pick": "best"})
    result = lookup(table, "qa", "easy", [CHEAP, MID, STRONG], best)
    assert (result.chosen, result.runner_up) == (MID, STRONG)


def test_max_mode_skips_stale_rows(hm):
    from .conftest import score_rows
    assert hm.set_scores(score_rows(overrides={STRONG: 45}))
    hm.labelled("summarise", "easy", metadata={"mode": "max"})
    assert hm.sent()["model"] == MID


# --- suggestions by mode ---

def test_suggest_orders_by_the_requested_mode_and_honours_limit(hm):
    eco = ask(hm, task_type="summarise", difficulty="easy", mode="eco", limit=5).json()
    top = ask(hm, task_type="summarise", difficulty="easy", metadata={"mode": "max"}, limit=3).json()
    assert eco["mode"] == "eco" and eco["suggestions"][0]["model"] == CHEAP
    assert len(eco["suggestions"]) == 5
    assert top["mode"] == "max" and [s["model"] for s in top["suggestions"]] == [STRONG, MID, CHEAP]
    assert top["pick"] == STRONG and top["suggestions"][0]["reason"].startswith("Highest pass rate")


def test_suggest_rejects_a_bad_limit(hm):
    for bad in (0, -1, "5", True):
        r = ask(hm, task_type="summarise", limit=bad)
        assert r.status_code == 400 and r.json()["error"]["code"] == "invalid_limit"


def test_suggest_labels_a_prompt_with_the_classifier(hm):
    hm.upstream.classifier_reply = '{"task_type": "code_review", "difficulty": "easy", "confidence": 0.9}'
    data = ask(hm, messages=[{"role": "user", "content": "Why does this loop never end?"}],
               mode="max", limit=5).json()
    assert len(hm.upstream.classifier_calls) == 1
    assert (data["task_type"], data["difficulty"], data["label_source"]) == ("code_review", "easy", "classifier")
    assert data["suggestions"][0]["model"] == STRONG
    assert hm.upstream.chat_calls == []  # suggest never calls a routed model


def test_suggest_with_a_failing_classifier_says_so(hm):
    hm.upstream.classifier_down = True
    r = ask(hm, messages=[{"role": "user", "content": "hello"}])
    assert r.status_code == 503 and r.json()["error"]["code"] == "classifier_failed"


def test_suggest_needs_a_task_type_or_messages(hm):
    r = ask(hm, mode="eco")
    assert r.status_code == 400 and r.json()["error"]["code"] == "missing_task_type"


def test_auto_reply_names_the_label_in_headers(hm):
    r = hm.labelled("summarise", "easy")
    assert r.headers["x-florouter-task-type"] == "summarise"
    assert r.headers["x-florouter-difficulty"] == "easy"


# --- the UI page ---

def test_ui_page_is_served(h):
    r = h.client.get("/ui")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/html")
    page = r.text
    for text in ("Eco", "Normal", "Max", "Auto-pilot", "/v1/route/suggest", "sessionStorage"):
        assert text in page
    assert "http://" not in page and "https://" not in page  # no external assets
    assert LOCAL_SMALL not in page  # nothing model-specific is hard-coded
