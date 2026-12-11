"""Contract test: FloRouter against a real LiteLLM proxy process.

The unit tests use a fake LiteLLM. This test checks the things that fake only
assumes: that the pinned LiteLLM version accepts the `fallbacks` list and the
routing metadata, tries fallbacks in order, streams, and reports enough for the
decision log. Re-run it whenever the pinned LiteLLM version changes (NFR-6).

It needs no provider key. Start LiteLLM with the mock config, then run pytest:

    litellm --config tests/florouter_contract/litellm.mock.yaml --port 4010
    LITELLM_CONTRACT_URL=http://127.0.0.1:4010 pytest tests/florouter_contract

Skipped when LITELLM_CONTRACT_URL is not set.
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone

import pytest
import yaml
from fastapi.testclient import TestClient

from florouter.app import create_app
from florouter.decision_log import read_records
from florouter.settings import Settings

LITELLM_URL = os.environ.get("LITELLM_CONTRACT_URL")
pytestmark = pytest.mark.skipif(not LITELLM_URL, reason="LITELLM_CONTRACT_URL is not set")

MASTER_KEY = "sk-contract-master"
CHEAP, MID, STRONG, BROKEN = "mock/cheap", "mock/mid", "mock/strong", "mock/broken"

POLICY = {
    "version": "contract",
    "default_model": STRONG,
    "quality_bar": 0.85,
    "confidence_threshold": 0.6,
    "task_types": {"summarise": "Condense text.", "code_review": "Review code."},
    "score_table": {"source": "scores.json"},
    "classifier": {"model": "mock/classifier", "timeout_ms": 5000},
}
POOL = {"version": "contract", "models": [
    {"name": name, "tags": ["vision"], "context_window": 100_000} for name in (BROKEN, CHEAP, MID, STRONG)
]}
RULES = {"version": "contract", "rules": [
    {"id": "context_window", "when": "always", "require": "fits_context"},
]}
# summarise/easy -> CHEAP then MID; code_review/easy -> BROKEN (cheapest) then MID.
SCORES = [
    ("summarise", "easy", CHEAP, 0.90, 0.001), ("summarise", "easy", MID, 0.95, 0.003),
    ("summarise", "easy", STRONG, 0.99, 0.010),
    ("code_review", "easy", BROKEN, 0.99, 0.0001), ("code_review", "easy", MID, 0.95, 0.003),
    ("code_review", "easy", STRONG, 0.99, 0.010),
]


@pytest.fixture
def router(tmp_path):
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    for name, data in (("policy.yaml", POLICY), ("pool.yaml", POOL), ("rules.yaml", RULES)):
        (config_dir / name).write_text(yaml.safe_dump(data), encoding="utf-8")
    now = datetime.now(timezone.utc).isoformat()
    rows = [{"task_type": t, "difficulty": d, "model": m, "pass_rate": p, "cost_per_request_usd": c,
             "tested_at": now} for t, d, m, p, c in SCORES]
    (config_dir / "scores.json").write_text(json.dumps(rows), encoding="utf-8")
    settings = Settings(
        config_dir=config_dir, data_dir=tmp_path / "data", litellm_base_url=LITELLM_URL.rstrip("/"),
        litellm_api_key=MASTER_KEY, upstream_key_mode="service", app_keys={"app-key": "flobrain"},
        config_check_seconds=0,
    )
    with TestClient(create_app(settings)) as client:
        client.log_path = tmp_path / "data" / "decision_log.jsonl"
        yield client


def chat(client, *, model="auto", task=None, stream=False, **meta):
    metadata = {"app": "flobrain", **meta}
    if task:
        metadata.update(task_type=task, difficulty="easy")
    body = {"model": model, "messages": [{"role": "user", "content": "Summarise: the cat sat on the mat."}],
            "metadata": metadata, "stream": stream}
    return client.post("/v1/chat/completions", json=body, headers={"authorization": "Bearer app-key"})


def last_record(client) -> dict:
    return read_records(client.log_path)[-1]


def test_litellm_is_reachable_and_not_a_banned_version(router):
    assert router.get("/ready").json()["litellm"]["reachable"] is True
    assert chat(router, task="summarise").status_code == 200
    ready = router.get("/ready").json()
    # LiteLLM reports its version on model responses; FloRouter remembers it.
    assert ready["litellm"]["version"], ready
    assert ready["litellm"]["banned"] is False
    assert ready["status"] == "ready", ready
    print("LiteLLM version:", ready["litellm"]["version"])


def test_routed_request_is_served_by_the_chosen_model(router):
    response = chat(router, task="summarise")
    assert response.status_code == 200, response.text
    assert response.json()["choices"][0]["message"]["content"] == "answer from cheap"
    assert response.headers["x-florouter-cause"] == "routed"
    assert response.headers["x-florouter-model"] == CHEAP
    record = last_record(router)
    assert record["chosen_model"] == CHEAP and record["runner_up"] == MID
    assert record["served_model"] == CHEAP and record["fallback_used"] is False
    assert record["tokens_in"] is not None and record["tokens_out"] is not None


def test_litellm_tries_the_runner_up_when_the_chosen_model_fails(router):
    response = chat(router, task="code_review")  # chosen: mock/broken
    assert response.status_code == 200, response.text
    assert response.json()["choices"][0]["message"]["content"] == "answer from mid"
    record = last_record(router)
    assert record["chosen_model"] == BROKEN and record["runner_up"] == MID
    assert record["served_model"] == MID
    assert record["fallback_used"] is True
    assert response.headers["x-florouter-model"] == MID


def test_streaming_is_relayed_and_logged(router):
    response = chat(router, task="summarise", stream=True)
    assert response.status_code == 200, response.text
    assert response.headers["content-type"].startswith("text/event-stream")
    text = response.text
    assert "data: " in text and text.rstrip().endswith("data: [DONE]")
    pieces = [json.loads(line[6:]) for line in text.splitlines() if line.startswith("data: {")]
    answer = "".join(c["delta"].get("content") or "" for p in pieces for c in p.get("choices", []))
    assert answer == "answer from cheap"
    record = last_record(router)
    assert record["stream"] is True and record["served_model"] == CHEAP


def test_streaming_falls_back_too(router):
    response = chat(router, task="code_review", stream=True)
    assert response.status_code == 200, response.text
    assert "answer from mid" in "".join(
        c["delta"].get("content") or ""
        for line in response.text.splitlines() if line.startswith("data: {")
        for c in json.loads(line[6:]).get("choices", [])
    )
    assert last_record(router)["served_model"] == MID


def test_classifier_can_run_through_litellm(router):
    response = chat(router)  # no task label: the classifier labels it
    assert response.status_code == 200, response.text
    record = last_record(router)
    assert record["label_source"] == "classifier"
    assert (record["task_type"], record["difficulty"], record["confidence"]) == ("summarise", "easy", 0.9)
    assert record["cause"] == "routed" and record["chosen_model"] == CHEAP


def test_explicit_model_and_routing_metadata_are_accepted_by_litellm(router):
    response = chat(router, model=MID, conversation_id="conv-1", private=False)
    assert response.status_code == 200, response.text
    assert response.json()["choices"][0]["message"]["content"] == "answer from mid"
    assert response.headers["x-florouter-cause"] == "explicit"


def test_all_models_failing_returns_litellms_error_unchanged(router):
    response = chat(router, model=BROKEN)
    assert response.status_code >= 400
    assert "error" in response.json()
    assert last_record(router)["status"] == response.status_code
