"""Round 1, sections A and B: privacy fails closed, malformed requests are refused before routing."""
from __future__ import annotations

import json

import pytest

from florouter.features import is_private

from .conftest import CHEAP, LOCAL_SMALL, LOCAL_VISION, MID, STRONG

LOCAL = {LOCAL_SMALL, LOCAL_VISION}


def sent_models(h) -> set[str]:
    sent = h.sent()
    return {sent["model"], *sent.get("fallbacks", [])}


# --- A1: metadata.private is private unless explicitly false -----------------

@pytest.mark.parametrize("value", [True, 1, 2, -1, 0.5, "1", "Y", "y", "yes", "true", "TRUE", " On ",
                                   "si", "private", "maybe", [], {}, ["no"]])
def test_a1_any_value_but_an_explicit_false_means_private(h, value):
    response = h.labelled(metadata={"private": value})
    assert response.status_code == 200
    assert sent_models(h) <= LOCAL
    assert h.last_record()["private"] is True


@pytest.mark.parametrize("value", [False, 0, 0.0, "false", "False", "0", "no", "NO", "off", "n", "", "  ", None])
def test_a1_only_explicit_false_values_mean_not_private(h, value):
    h.labelled(metadata={"private": value})
    assert h.sent()["model"] == CHEAP
    assert h.last_record()["private"] is False


def test_a1_absent_private_flag_means_not_private():
    assert is_private(None) is False
    assert is_private(1) is True and is_private("Y") is True


def test_a1_private_as_integer_1_never_reaches_a_cloud_model_on_any_path(h):
    """HR-25: the request that leaked in the stress run, on the routed, bypass and classifier paths."""
    h.labelled("summarise", "hard", metadata={"private": 1})
    assert sent_models(h) <= LOCAL
    h.chat(metadata={"app": "flobrain", "private": "Y"})  # no label: the classifier is not local
    assert sent_models(h) <= LOCAL and h.upstream.classifier_calls == []
    h.set_policy(bypass=True)
    h.labelled(metadata={"private": 1})
    assert sent_models(h) <= LOCAL


# --- A2: always-enforced rules hold for every model named in a request --------

def test_a2_private_named_local_model_drops_a_client_supplied_cloud_fallback(h):
    """HR-32: private, named local model, the client adds a cloud fallback, the local model is down."""
    h.upstream.failing_models = {LOCAL_SMALL}
    response = h.chat(model=LOCAL_SMALL, metadata={"app": "flobrain", "private": True}, fallbacks=[STRONG])
    sent = h.sent()
    assert sent["model"] == LOCAL_SMALL
    assert "fallbacks" not in sent  # no allowed fallback left, so the key is dropped
    assert response.status_code >= 500  # an error is acceptable; a cloud answer is not
    assert response.headers.get("x-florouter-model") != STRONG
    record = h.last_record()
    assert record["cause"] == "explicit"
    assert "client_fallbacks_removed_by_rule" in record["detail"]


def test_a2_allowed_client_fallbacks_are_kept_and_the_rest_removed(h):
    h.upstream.failing_models = {LOCAL_SMALL}
    response = h.chat(model=LOCAL_SMALL, metadata={"app": "flobrain", "private": "yes"},
                      fallbacks=[STRONG, LOCAL_VISION, "vendor/unknown", {"model": MID}, {"model": LOCAL_VISION}, 7])
    assert response.status_code == 200
    assert h.sent()["fallbacks"] == [LOCAL_VISION, {"model": LOCAL_VISION}]
    assert response.headers["x-florouter-model"] == LOCAL_VISION
    assert h.last_record()["served_model"] == LOCAL_VISION


@pytest.mark.parametrize("field", ["fallbacks", "context_window_fallbacks", "content_policy_fallbacks"])
def test_a2_every_litellm_fallback_field_is_screened(h, field):
    h.chat(model=LOCAL_SMALL, metadata={"app": "flobrain", "private": True}, **{field: [{LOCAL_SMALL: [STRONG]}]})
    assert field not in h.sent()  # an entry whose model cannot be read is removed: fail closed


def test_a2_client_fallbacks_on_a_public_named_request_are_forwarded_as_sent(h):
    body = {"model": MID, "messages": [{"role": "user", "content": "hi"}], "metadata": {"app": "flobrain"},
            "fallbacks": [STRONG, "vendor/anything"]}
    raw = json.dumps(body).encode()
    response = h.client.post("/v1/chat/completions", content=raw,
                             headers={"authorization": "Bearer key-flobrain", "content-type": "application/json"})
    assert response.status_code == 200
    assert h.upstream.chat_calls[-1]["raw"] == raw


def test_a2_private_named_cloud_model_is_still_refused(h):
    response = h.chat(model=STRONG, metadata={"app": "flobrain", "private": "Y"}, fallbacks=[LOCAL_SMALL])
    assert response.status_code == 400
    assert h.upstream.chat_calls == []


# --- B: malformed requests are refused before routing ------------------------

def post(h, body: dict):
    return h.client.post("/v1/chat/completions", json=body, headers={"authorization": "Bearer key-flobrain"})


def base(**changes) -> dict:
    body = {"model": "auto", "messages": [{"role": "user", "content": "Summarise this note."}],
            "metadata": {"app": "flobrain"}}
    body.update(changes)
    return {k: v for k, v in body.items() if v is not ...}


@pytest.mark.parametrize("body, code", [
    (base(messages=...), "missing_messages"),
    (base(messages="hello"), "invalid_messages"),
    (base(messages=[]), "invalid_messages"),
    (base(messages=["hello"]), "invalid_messages"),
    (base(messages=[{"content": "hi"}]), "invalid_role"),
    (base(messages=[{"role": "robot", "content": "hi"}]), "invalid_role"),
    (base(messages=[{"role": "user", "content": ""}]), "empty_messages"),
    (base(messages=[{"role": "user", "content": " \n\t"}]), "empty_messages"),
    (base(messages=[{"role": "user", "content": None}]), "empty_messages"),
    (base(messages=[{"role": "user", "content": [{"type": "text", "text": "  "}]}]), "empty_messages"),
    (base(messages=[{"role": "user", "content": 42}]), "invalid_content"),
    (base(messages=[{"role": "user", "content": [{"type": "text"}]}]), "invalid_content"),
    (base(messages=[{"role": "user", "content": [{"type": "image_url", "image_url": {}}]}]), "invalid_content"),
    (base(max_tokens=-5), "invalid_max_tokens"),
    (base(max_tokens=0), "invalid_max_tokens"),
    (base(max_tokens="abc"), "invalid_max_tokens"),
    (base(max_tokens=True), "invalid_max_tokens"),
    (base(max_completion_tokens=1.5), "invalid_max_tokens"),
])
def test_b_malformed_request_is_refused_with_a_400_before_any_call(h, body, code):
    response = post(h, body)
    assert response.status_code == 400
    error = response.json()["error"]
    assert error["code"] == code and error["type"] == "invalid_request_error" and error["message"]
    assert h.upstream.classifier_calls == [] and h.upstream.chat_calls == []


@pytest.mark.parametrize("part_type", ["input_image", "input_text", "image", "banana", None])
def test_b_content_part_types_outside_chat_completions_get_a_400_not_a_500(h, part_type):
    """HR-17: an input_image part reached LiteLLM, which failed it on every fallback and answered 500."""
    content = [{"type": "text", "text": "what is this"}, {"type": part_type, "image_url": "data:,x"}]
    response = h.labelled(content=content)
    assert response.status_code == 400
    error = response.json()["error"]
    assert error["code"] == "unsupported_content_part"
    assert error["param"] == "messages[0].content[1]" and "image_url" in error["message"]
    assert h.upstream.chat_calls == []


def test_b_valid_shapes_still_pass(h):
    messages = [
        {"role": "system", "content": "You are helpful."},
        {"role": "user", "content": [{"type": "text", "text": "look"},
                                     {"type": "image_url", "image_url": {"url": "data:,x"}}]},
        {"role": "assistant", "content": None, "tool_calls": [{"id": "1", "type": "function",
                                                               "function": {"name": "f", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "1", "content": "result"},
        {"role": "user", "content": "and now?"},
    ]
    assert h.labelled(messages=messages, max_tokens=50).status_code == 200
    assert h.labelled(max_tokens=None).status_code == 200  # null is the same as absent


def test_b_checks_can_be_switched_off(h):
    h.set_policy(requests={"check": False})
    assert h.labelled(content="").status_code == 200


def test_b_model_auto_is_case_insensitive(h):
    for name in ("Auto", "AUTO", " auto "):
        response = h.labelled(model=name)
        assert response.status_code == 200
        assert response.headers["x-florouter-cause"] == "routed"
        assert h.sent()["model"] == CHEAP


def test_b_app_task_type_and_difficulty_are_trimmed_and_lower_cased(h):
    h.labelled(" Summarise ", "EASY")
    record = h.last_record()
    assert (record["task_type"], record["difficulty"], record["cause"]) == ("summarise", "easy", "routed")
    assert record["chosen_model"] == CHEAP
