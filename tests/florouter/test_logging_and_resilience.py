"""Decision log, score-table resilience, alerts, shadow sampling and the failure drills.

FR-27, NFR-2, NFR-4, NFR-5, NFR-8, NFR-12, and the Phase 2 and Phase 3 failure
drills from the SRS acceptance table.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from florouter.alerts import Alerts
from florouter.config import AlertsCfg
from florouter.decision_log import CAUSES, FIELDS
from florouter.report import percentile, summarise
from florouter.score_table import ScoreTableError, ScoreTableStore, parse_rows
from florouter.shadow import ShadowSampler

from .conftest import CHEAP, MID, STRONG, score_rows

SRS_FIELDS = [
    "request_id", "ts", "app", "conversation_id", "cause", "rule_hits",
    "task_type", "difficulty", "confidence", "label_source", "signals",
    "chosen_model", "runner_up", "served_model", "fallback_used",
    "tokens_in", "tokens_out", "cost_usd", "routing_ms", "total_ms",
]


# --- FR-27: one decision record per request, with the SRS fields -------------

def test_fr27_every_request_writes_exactly_one_record(h):
    h.labelled()                                   # routed
    h.chat()                                       # routed via the classifier
    h.chat(model=MID)                              # explicit
    h.labelled(stream=True)                        # streamed
    h.labelled("extraction")                       # unknown_task
    h.labelled(content="word " * 200_000)          # refused by a hard rule
    records = h.records()
    assert len(records) == 6
    assert len({r["request_id"] for r in records}) == 6


def test_fr27_record_holds_every_srs_field(h):
    h.chat(metadata={"app": "flobrain", "conversation_id": "conv-9"})
    record = h.last_record()
    for name in SRS_FIELDS:
        assert name in record, name
    assert set(record) == set(FIELDS)
    assert record["app"] == "flobrain" and record["conversation_id"] == "conv-9"
    assert record["cause"] == "routed"
    assert record["rule_hits"] == []
    assert (record["task_type"], record["difficulty"], record["label_source"]) == ("summarise", "easy", "classifier")
    assert record["confidence"] == 0.9
    assert (record["chosen_model"], record["runner_up"], record["served_model"]) == (CHEAP, MID, CHEAP)
    assert record["fallback_used"] is False
    assert (record["tokens_in"], record["tokens_out"]) == (11, 5)
    assert record["cost_usd"] == pytest.approx(0.000123)
    assert 0 <= record["routing_ms"] <= record["total_ms"]
    assert datetime.fromisoformat(record["ts"]).tzinfo is not None


def test_nfr12_every_record_carries_a_known_cause(h):
    h.labelled()
    h.chat(model=MID)
    h.labelled("extraction")
    h.labelled("code_review", "hard")
    h.upstream.classifier_reply = "garbage"
    h.chat()
    h.set_policy(bypass=True)
    h.labelled()
    causes = [r["cause"] for r in h.records()]
    assert causes == ["routed", "explicit", "unknown_task", "no_passing_model", "classifier_failed", "bypass"]
    assert set(causes) <= CAUSES


def test_nfr8_prompt_text_is_never_written_to_the_decision_log(h):
    h.chat("PROMPT-MARKER-PUBLIC tell me about llamas")
    h.chat("PROMPT-MARKER-PRIVATE my salary is secret", metadata={"app": "flobrain", "private": True})
    h.labelled(content="PROMPT-MARKER-STREAM", stream=True)
    log_text = h.log_path.read_text(encoding="utf-8")
    assert "PROMPT-MARKER" not in log_text
    assert "Hello from the model" not in log_text  # nor the answer
    assert [r["private"] for r in h.records()] == [False, True, False]


def test_decision_log_write_failure_still_returns_the_response_and_raises_an_alert(h):
    h.state.decision_log.path = h.data_dir  # a directory: every append fails
    response = h.labelled()
    assert response.status_code == 200
    assert response.content == h.upstream.last_body
    assert h.state.alerts.counts["decision_log_write_failed"] == 1
    assert h.state.alerts.recent[-1]["alert"] == "decision_log_write_failed"

    streamed = h.labelled(stream=True)
    assert streamed.status_code == 200
    assert h.state.alerts.counts["decision_log_write_failed"] == 2


# --- NFR-2: routing overhead when the app sends the task type ----------------

def test_nfr2_routing_overhead_with_an_app_label_is_under_20ms_at_p95(h):
    for _ in range(200):
        assert h.labelled().status_code == 200
    overhead = [r["routing_ms"] for r in h.records()]
    assert percentile(overhead, 95) <= 20, f"p95 routing overhead was {percentile(overhead, 95)} ms"


# --- NFR-5: keep routing from the cached score table -------------------------

def test_nfr5_routing_continues_from_the_cached_copy_when_the_source_is_gone(h):
    h.labelled()
    h.scores_path.unlink()  # FloBrain's table disappears
    assert h.refresh_scores() is False
    response = h.labelled()
    assert response.status_code == 200
    assert h.sent()["model"] == CHEAP and h.last_record()["cause"] == "routed"
    assert h.state.alerts.counts["score_table_unreadable"] >= 1
    assert h.client.get("/ready").json()["score_table"]["source_ok"] is False


def test_nfr5_a_restart_with_the_source_down_loads_the_copy_on_disk(make_harness, tmp_path):
    first = make_harness("first")
    cache = first.data_dir / "score_table.cache.json"
    assert cache.exists()

    second = make_harness("second", data_dir=first.data_dir, score_table_source=str(tmp_path / "missing.json"))
    assert second.state.scores.origin == "cache"
    second.labelled()
    assert second.sent()["model"] == CHEAP and second.last_record()["cause"] == "routed"


def test_score_table_unreadable_with_no_copy_uses_the_default_model(make_harness, tmp_path):
    harness = make_harness(score_table_source=str(tmp_path / "missing.json"))
    assert harness.state.scores.origin == "none"
    response = harness.labelled()
    assert response.status_code == 200
    assert harness.sent()["model"] == STRONG
    record = harness.last_record()
    assert record["cause"] == "no_passing_model" and record["detail"] == "score_table_unavailable"


def test_a_corrupt_score_table_does_not_replace_the_good_copy(h):
    h.scores_path.write_text("{ this is not json", encoding="utf-8")
    assert h.refresh_scores() is False
    h.labelled()
    assert h.sent()["model"] == CHEAP


def test_score_table_refresh_picks_up_new_rows(h):
    rows = score_rows()
    for row in rows:
        if row["model"] == CHEAP:
            row["pass_rate"] = 0.10  # FloBrain re-tested the cheap model and it now fails
    assert h.set_scores(rows)
    h.labelled()
    assert h.sent()["model"] == MID


def test_score_table_can_be_read_over_http(tmp_path):
    import asyncio

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"rows": score_rows()})

    async def run() -> ScoreTableStore:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            store = ScoreTableStore(lambda: "http://flobrain.test/scores", tmp_path / "cache.json", client)
            await store.start()
            return store

    store = asyncio.run(run())
    assert store.origin == "source" and len(store.table.rows) == len(score_rows())
    assert (tmp_path / "cache.json").exists()


def test_score_table_parses_csv_and_skips_bad_rows():
    now = datetime.now(timezone.utc).isoformat()
    text = (
        "task_type,difficulty,model,model_version,pass_rate,n_items,cost_per_request_usd,"
        "latency_p50_ms,latency_p95_ms,grader,tested_at\n"
        f"summarise,easy,cloud/cheap,v1,0.9,50,0.001,400,900,rule,{now}\n"
        f"summarise,easy,cloud/mid,v1,1.9,50,0.003,400,900,rule,{now}\n"  # pass rate out of range
    )
    rows = parse_rows(text, is_csv=True)
    assert [r.model for r in rows] == ["cloud/cheap"]
    assert rows[0].tested_at.tzinfo is not None
    with pytest.raises(ScoreTableError):
        parse_rows("[]", is_csv=False)


# --- failure drills from the acceptance table --------------------------------

def test_phase2_failure_drill_stop_the_score_table_then_switch_on_bypass(make_harness, tmp_path):
    """Stop the score table, then switch on bypass, under test traffic: 0 failed requests."""
    harness = make_harness()
    statuses = [harness.labelled().status_code for _ in range(20)]

    harness.scores_path.unlink()
    harness.refresh_scores()
    statuses += [harness.labelled().status_code for _ in range(20)]
    statuses += [harness.chat().status_code for _ in range(10)]

    harness.set_policy(bypass=True)
    statuses += [harness.labelled().status_code for _ in range(20)]

    assert statuses.count(200) == len(statuses) == 70
    records = harness.records()
    assert len(records) == 70
    assert all(r["cause"] == "bypass" and r["chosen_model"] == STRONG for r in records[-20:])


def test_phase3_failure_drill_stop_the_classifier(h):
    """Stop the classifier under test traffic: 0 failed requests, every record classifier_failed."""
    h.upstream.classifier_down = True
    statuses = [h.chat(f"request number {i}").status_code for i in range(50)]
    assert statuses.count(200) == 50
    records = h.records()
    assert len(records) == 50
    assert all(r["cause"] == "classifier_failed" for r in records)
    assert all(r["chosen_model"] == STRONG for r in records)


def test_nfr4_an_unexpected_routing_error_still_serves_the_request(h, monkeypatch):
    async def explode(*args, **kwargs):
        raise RuntimeError("bug in routing")

    monkeypatch.setattr(h.state.engine, "decide", explode)
    response = h.labelled()
    assert response.status_code == 200
    assert h.sent()["model"] == STRONG
    assert h.last_record()["cause"] == "routing_error"

    private = h.labelled(metadata={"private": True})  # privacy still holds on this path
    assert private.status_code == 200
    assert h.sent()["model"].startswith("local/")


# --- NFR-12: alert on a rise in fallbacks ------------------------------------

def test_nfr12_alert_fires_when_the_fallback_rate_climbs(h):
    h.set_policy(alerts={"fallback_window": 20, "fallback_min_requests": 10, "fallback_rate_threshold": 0.3})
    for _ in range(10):
        h.labelled()
    assert h.state.alerts.counts["fallback_rate_high"] == 0
    h.upstream.failing_models = {CHEAP}
    for _ in range(10):
        h.labelled()
    assert h.state.alerts.counts["fallback_rate_high"] >= 1


def test_alert_repeats_are_held_back():
    alerts = Alerts()
    cfg = AlertsCfg(fallback_window=10, fallback_min_requests=5, fallback_rate_threshold=0.1, repeat_after_seconds=300)
    for _ in range(10):
        alerts.observe_fallback(True, cfg)
    assert alerts.counts["fallback_rate_high"] == 6  # counted every time
    assert len(alerts.recent) == 1                    # sent once


# --- shadow sampling ---------------------------------------------------------

def test_shadow_sampling_is_off_by_default(h):
    h.labelled()
    assert not (h.data_dir / "shadow_samples.jsonl").exists()


def test_shadow_sample_keeps_the_prompt_and_answer_but_never_for_private_requests(h):
    h.set_policy(shadow={"sample_rate": 1.0})
    h.labelled(content="SHADOW-PUBLIC prompt")
    h.labelled(content="SHADOW-STREAM prompt", stream=True)
    h.labelled(content="SHADOW-PRIVATE prompt", metadata={"private": True})
    samples = [json.loads(line) for line in (h.data_dir / "shadow_samples.jsonl").read_text("utf-8").splitlines()]
    assert len(samples) == 2
    assert samples[0]["messages"][0]["content"] == "SHADOW-PUBLIC prompt"
    assert samples[0]["response_text"] == "Hello from the model"
    assert samples[1]["response_text"] == "Hello"  # rebuilt from the stream
    assert "SHADOW-PRIVATE" not in (h.data_dir / "shadow_samples.jsonl").read_text("utf-8")
    assert "SHADOW-" not in h.log_path.read_text("utf-8")


def test_shadow_samples_are_deleted_after_the_retention_period(tmp_path):
    path = tmp_path / "shadow.jsonl"
    now = datetime.now(timezone.utc)
    old = {"request_id": "old", "ts": (now - timedelta(days=91)).isoformat(), "messages": []}
    new = {"request_id": "new", "ts": (now - timedelta(days=89)).isoformat(), "messages": []}
    path.write_text(json.dumps(old) + "\n" + json.dumps(new) + "\n", encoding="utf-8")
    assert ShadowSampler(path).purge(retention_days=90) == 1
    kept = [json.loads(line)["request_id"] for line in path.read_text("utf-8").splitlines()]
    assert kept == ["new"]


# --- report ------------------------------------------------------------------

def test_report_summarises_the_decision_log(h):
    h.labelled()
    h.chat()
    h.labelled("extraction")
    h.upstream.failing_models = {CHEAP}
    h.labelled()
    summary = summarise(h.records())
    assert summary["requests"] == 4
    assert summary["causes"] == {"routed": 3, "unknown_task": 1}
    assert summary["records_without_cause"] == 0
    assert summary["fallback_rate"] == pytest.approx(1 / 3, abs=1e-3)
    assert summary["spend_usd"] == pytest.approx(4 * 0.000123)
    assert summary["spend_by_app"] == {"flobrain": pytest.approx(4 * 0.000123)}
    assert summary["routing_ms"]["app"]["n"] == 3 and summary["routing_ms"]["classifier"]["n"] == 1
