"""Gateway, pool and key handling: FR-1 to FR-4, FR-6, NFR-7."""
from __future__ import annotations

import json

import httpx
import pytest

from florouter.upstream import resolve_served, response_cost

from .conftest import CHEAP, LOCAL_SMALL, LOCAL_VISION, MID, STRONG


# --- FR-1: OpenAI-style requests, response returned unchanged ----------------

def test_fr1_response_body_is_returned_unchanged(h):
    response = h.labelled()
    assert response.status_code == 200
    assert response.content == h.upstream.last_body
    assert response.headers["content-type"] == "application/json"
    assert response.json()["choices"][0]["message"]["content"] == "Hello from the model"


def test_fr1_streaming_response_is_returned_unchanged(h):
    response = h.labelled(stream=True)
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    assert response.content == b"".join(h.upstream.last_chunks)
    assert response.content.endswith(b"data: [DONE]\n\n")
    assert h.sent()["stream"] is True


def test_fr1_streaming_request_is_logged_with_usage_and_served_model(h):
    h.labelled(stream=True)
    record = h.last_record()
    assert record["stream"] is True
    assert record["served_model"] == CHEAP  # read from a chunk that spans two network reads
    assert (record["tokens_in"], record["tokens_out"]) == (11, 2)
    assert record["status"] == 200


def test_fr1_upstream_error_is_passed_through_unchanged(h):
    h.upstream.error_status = 429
    response = h.labelled()
    assert response.status_code == 429
    assert response.content == h.upstream.last_body
    assert response.headers["retry-after"] == "7"
    assert h.last_record()["status"] == 429


def test_fr1_request_fields_reach_litellm_untouched(h):
    h.labelled(temperature=0.2, max_tokens=50, tools=[{"type": "function", "function": {"name": "f"}}])
    sent = h.sent()
    assert sent["temperature"] == 0.2
    assert sent["max_tokens"] == 50
    assert sent["tools"][0]["function"]["name"] == "f"
    assert sent["messages"] == [{"role": "user", "content": "Summarise this note for me."}]


# --- FR-2: `auto` routes, any other model name skips routing -----------------

def test_fr2_auto_triggers_routing(h):
    response = h.labelled()
    assert h.sent()["model"] == CHEAP
    assert response.headers["x-florouter-cause"] == "routed"
    assert response.headers["x-florouter-model"] == CHEAP


def test_fr2_named_model_skips_routing_and_is_forwarded_as_sent(h):
    body = {"model": MID, "messages": [{"role": "user", "content": "hi"}], "metadata": {"app": "flobrain"},
            "fallbacks": ["caller/own-fallback"]}
    raw = json.dumps(body).encode()
    response = h.client.post("/v1/chat/completions", content=raw,
                             headers={"authorization": "Bearer key-flobrain", "content-type": "application/json"})
    assert response.status_code == 200
    assert h.upstream.chat_calls[-1]["raw"] == raw  # byte for byte
    assert h.upstream.classifier_calls == []
    assert response.headers["x-florouter-cause"] == "explicit"
    record = h.last_record()
    assert record["cause"] == "explicit"
    assert record["chosen_model"] == MID
    assert record["task_type"] is None


def test_fr2_model_field_is_required(h):
    response = h.client.post("/v1/chat/completions", json={"messages": [{"role": "user", "content": "hi"}], "metadata": {"app": "flobrain"}},
                             headers={"authorization": "Bearer key-flobrain"})
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "missing_model"


# --- FR-3 / NFR-7: every call goes through LiteLLM, keys stay there ----------

def test_fr3_every_model_call_goes_to_the_litellm_proxy(h):
    h.labelled()
    h.chat(model="any/model")
    assert len(h.upstream.chat_calls) == 2  # the fake only records calls made to litellm.test


def test_nfr7_service_mode_sends_the_service_key_not_the_app_key(h):
    h.labelled()
    assert h.upstream.chat_calls[-1]["headers"]["authorization"] == "Bearer sk-litellm-service"


def test_fr6_caller_mode_forwards_each_apps_own_key(make_harness):
    harness = make_harness(upstream_key_mode="caller", litellm_api_key=None)
    harness.labelled()
    assert harness.upstream.chat_calls[-1]["headers"]["authorization"] == "Bearer key-flobrain"
    harness.labelled(key="key-n8n", metadata={"app": "n8n"})
    assert harness.upstream.chat_calls[-1]["headers"]["authorization"] == "Bearer key-n8n"


def test_nfr7_request_without_a_key_is_refused(h):
    response = h.labelled(key=None)
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "missing_api_key"
    assert h.upstream.chat_calls == []


def test_nfr7_request_with_an_unknown_key_is_refused(h):
    response = h.labelled(key="not-a-real-key")
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "invalid_api_key"
    assert h.upstream.chat_calls == []


def test_nfr7_no_configured_keys_refuses_everything(make_harness):
    harness = make_harness(app_keys={})
    assert harness.labelled().status_code == 401


def test_key_cannot_be_used_for_another_apps_name(h):
    response = h.labelled(key="key-n8n")  # metadata.app says flobrain
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "app_mismatch"
    assert h.upstream.chat_calls == []


def test_metadata_app_is_required(h):
    response = h.chat(metadata={})
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "missing_app"


def test_metadata_app_can_fall_back_to_the_keys_app_when_policy_allows(h):
    h.set_policy(require_metadata_app=False)
    response = h.chat(metadata={"task_type": "summarise", "difficulty": "easy"}, key="key-n8n")
    assert response.status_code == 200
    assert h.last_record()["app"] == "n8n"


# --- FR-4: any model behind a LiteLLM key is callable by name ----------------

def test_fr4_model_outside_the_pool_is_callable_by_name(h):
    response = h.chat(model="anthropic/some-new-model")
    assert response.status_code == 200
    assert h.sent()["model"] == "anthropic/some-new-model"
    assert h.last_record()["cause"] == "explicit"


# --- fallbacks and response headers ------------------------------------------

def test_fr18_runner_up_then_default_are_sent_as_fallbacks(h):
    h.labelled()
    # Runner-up, then the default model, then the other allowed models strongest first (C1).
    assert h.sent()["fallbacks"] == [MID, STRONG, LOCAL_VISION, LOCAL_SMALL]


def test_caller_supplied_fallbacks_are_replaced_when_routing(h):
    h.labelled(fallbacks=["some/unvetted-model"], context_window_fallbacks=[{"cloud/cheap": ["x/y"]}])
    assert h.sent()["fallbacks"] == [MID, STRONG, LOCAL_VISION, LOCAL_SMALL]
    assert "context_window_fallbacks" not in h.sent()


def test_chosen_model_failure_is_served_by_the_runner_up(h):
    h.upstream.failing_models = {CHEAP}
    response = h.labelled()
    assert response.status_code == 200
    assert response.headers["x-florouter-model"] == MID
    record = h.last_record()
    assert record["chosen_model"] == CHEAP
    assert record["served_model"] == MID
    assert record["fallback_used"] is True


def test_runner_up_failure_is_served_by_the_default_model(h):
    h.upstream.failing_models = {CHEAP, MID}
    response = h.labelled()
    assert response.status_code == 200
    assert h.last_record()["served_model"] == STRONG


def test_litellm_unreachable_returns_an_openai_style_error_and_still_logs(h):
    h.upstream.litellm_down = True
    response = h.labelled()
    assert response.status_code == 502
    assert response.json()["error"]["code"] == "litellm_unreachable"
    record = h.last_record()
    assert record["status"] == 502
    assert "litellm_unreachable" in record["detail"]


def test_invalid_json_body_is_rejected(h):
    response = h.client.post("/v1/chat/completions", content=b"{not json",
                             headers={"authorization": "Bearer key-flobrain"})
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "invalid_json"


# --- service endpoints -------------------------------------------------------

def test_models_endpoint_lists_auto_and_the_pool(h):
    response = h.client.get("/v1/models", headers={"authorization": "Bearer key-flobrain"})
    ids = [m["id"] for m in response.json()["data"]]
    assert ids[0] == "auto" and CHEAP in ids and STRONG in ids
    assert h.client.get("/v1/models").status_code == 401


def test_health_and_ready(h):
    assert h.client.get("/health").json() == {"status": "healthy"}
    ready = h.client.get("/ready").json()
    assert ready["status"] == "ready"
    assert ready["score_table"]["origin"] == "source"
    assert ready["litellm"] == {"reachable": True, "version": None, "banned": False}
    h.labelled()  # LiteLLM reports its version on model responses
    assert h.client.get("/ready").json()["litellm"]["version"] == "1.80.0"


def test_ready_reports_an_unreachable_litellm(h):
    h.upstream.litellm_down = True
    ready = h.client.get("/ready").json()
    assert ready["status"] == "degraded" and ready["litellm"]["reachable"] is False


@pytest.mark.parametrize("version", ["1.82.7", "1.82.8"])
def test_nfr6_banned_litellm_version_raises_an_alert(h, version):
    h.upstream.litellm_version = version
    assert h.labelled().status_code == 200
    assert h.state.alerts.counts["litellm_banned_version"] == 1
    ready = h.client.get("/ready").json()
    assert ready["status"] == "degraded"
    assert ready["litellm"] == {"reachable": True, "version": version, "banned": True}


def test_served_model_falls_back_to_the_name_in_the_response_body(h):
    h.upstream.send_model_group = False
    h.upstream.failing_models = {CHEAP}
    for stream in (False, True):
        h.labelled(stream=stream)
        record = h.last_record()
        # The body says "mid-2026-01-01"; that maps back to the LiteLLM name.
        assert record["served_model"] == MID and record["fallback_used"] is True


def test_streaming_response_names_the_model_that_answered(h):
    h.upstream.failing_models = {CHEAP}
    response = h.labelled(stream=True)
    assert response.headers["x-florouter-model"] == MID


def test_cost_is_read_from_either_litellm_cost_header():
    assert response_cost(httpx.Headers({"x-litellm-response-cost": "0.5"})) == 0.5
    assert response_cost(httpx.Headers({"x-litellm-response-cost-original": "0.25"})) == 0.25
    assert response_cost(httpx.Headers({})) is None


def test_resolve_served_prefers_the_longest_matching_name():
    candidates = ["openai/gpt-4o", "openai/gpt-4o-mini"]
    assert resolve_served("gpt-4o-mini-2024-07-18", candidates) == "openai/gpt-4o-mini"
    assert resolve_served("gpt-4o-2024-08-06", candidates) == "openai/gpt-4o"
    assert resolve_served("something-else", candidates) == "something-else"
    assert resolve_served(None, candidates) is None
