"""Task label and classifier: FR-11, FR-12, FR-15, FR-16, NFR-3; signals FR-29, FR-30."""
from __future__ import annotations

import json

import pytest

from florouter.classifier import ClassifierError, build_rubric, parse_label
from florouter.config import Policy, TokensCfg
from florouter.features import classifier_excerpt

from .conftest import CHEAP, CLASSIFIER_MODEL, MID, POLICY, STRONG


def reply(**fields) -> str:
    return json.dumps(fields)


# --- FR-11: a task type from the app skips the classifier --------------------

def test_fr11_app_task_type_is_used_and_the_classifier_is_skipped(h):
    h.labelled("code_review", "easy")
    assert h.upstream.classifier_calls == []
    record = h.last_record()
    assert record["label_source"] == "app"
    assert (record["task_type"], record["difficulty"], record["confidence"]) == ("code_review", "easy", None)
    assert record["chosen_model"] == MID


def test_request_without_a_task_type_is_labelled_by_the_classifier(h):
    h.upstream.classifier_reply = reply(task_type="summarise", difficulty="easy", confidence=0.91)
    response = h.chat()
    assert response.status_code == 200
    assert len(h.upstream.classifier_calls) == 1
    record = h.last_record()
    assert record["label_source"] == "classifier"
    assert (record["task_type"], record["difficulty"], record["confidence"]) == ("summarise", "easy", 0.91)
    assert record["cause"] == "routed" and record["chosen_model"] == CHEAP


# --- FR-12: JSON with task type, difficulty and confidence; never a model ----

def test_fr12_classifier_request_follows_the_srs_shape(h):
    messages = [
        {"role": "system", "content": "SYSTEM-PROMPT-TEXT"},
        {"role": "user", "content": "turn one"},
        {"role": "assistant", "content": "turn two"},
        {"role": "user", "content": "turn three"},
        {"role": "assistant", "content": "turn four"},
        {"role": "user", "content": "turn five"},
        {"role": "assistant", "content": "turn six"},
        {"role": "user", "content": [{"type": "text", "text": "the last user turn"},
                                     {"type": "image_url", "image_url": {"url": "data:image/png;base64,SECRETIMAGE"}}]},
    ]
    h.chat(messages=messages)
    call = h.upstream.classifier_calls[-1]["body"]
    assert call["model"] == CLASSIFIER_MODEL
    assert call["max_tokens"] == 32
    assert call["stream"] is False
    rubric, user = call["messages"][0]["content"], call["messages"][1]["content"]
    assert "summarise" in rubric and "code_review" in rubric and "Never name a model" in rubric
    # The system prompt is given as marked context (E3), apart from the conversation.
    context, excerpt = user.split("<conversation>")
    assert "<system_prompt>\nSYSTEM-PROMPT-TEXT\n</system_prompt>" in context
    # The last user turn plus up to 3 earlier turns; nothing older, no image data.
    assert "the last user turn" in excerpt
    for kept in ("turn four", "turn five", "turn six"):
        assert kept in excerpt
    for dropped in ("turn one", "turn two", "turn three", "SYSTEM-PROMPT-TEXT", "SECRETIMAGE"):
        assert dropped not in excerpt
    assert "SECRETIMAGE" not in context
    assert "[image]" in excerpt


def test_fr12_classifier_input_is_cut_to_the_token_limit(h):
    h.chat("x" * 100_000)
    excerpt = h.upstream.classifier_calls[-1]["body"]["messages"][1]["content"]
    assert len(excerpt) < 2000 * 4 + 200  # 2,000 tokens at 4 chars each, plus the wrapper


@pytest.mark.parametrize("bad_reply", [
    reply(task_type="summarise", difficulty="easy", confidence=0.9, model="cloud/strong"),  # names a model
    reply(model="cloud/strong"),
    reply(task_type="poetry", difficulty="easy", confidence=0.9),       # not on the task list
    reply(task_type="summarise", difficulty="medium", confidence=0.9),  # unknown difficulty
    reply(task_type="summarise", difficulty="easy", confidence=1.7),    # out of range
    reply(task_type="summarise", difficulty="easy", confidence="high"),
    reply(task_type="summarise", difficulty="easy"),                    # field missing
    "cloud/strong",
    "",
    "[1, 2, 3]",
])
def test_fr12_fr16_invalid_classifier_output_routes_to_the_default_model(h, bad_reply):
    h.upstream.classifier_reply = bad_reply
    response = h.chat()
    assert response.status_code == 200
    assert h.sent()["model"] == STRONG
    record = h.last_record()
    assert record["cause"] == "classifier_failed"
    assert record["detail"] == "classifier_invalid_output"


def test_fr12_output_wrapped_in_think_tags_or_a_code_fence_is_still_read(h):
    label = reply(task_type="summarise", difficulty="easy", confidence=0.9)
    for i, text in enumerate((f"<think>maybe {{\"x\": 1}} hmm</think>\n{label}", f"```json\n{label}\n```")):
        h.upstream.classifier_reply = text
        h.chat(f"prompt {i}")  # a new prompt each time, so the label cache does not answer
        assert h.last_record()["cause"] == "routed", text


# --- FR-15: low confidence raises the difficulty one level -------------------

def test_fr15_low_confidence_is_treated_as_the_harder_difficulty(h):
    h.upstream.classifier_reply = reply(task_type="summarise", difficulty="easy", confidence=0.4)
    h.chat()
    record = h.last_record()
    assert record["difficulty"] == "hard"
    assert record["confidence"] == 0.4
    assert record["chosen_model"] == MID  # summarise/hard, not summarise/easy (CHEAP)
    assert "low_confidence_treated_as_harder" in record["detail"]


def test_fr15_confidence_at_or_above_the_threshold_keeps_the_label(h):
    h.upstream.classifier_reply = reply(task_type="summarise", difficulty="easy", confidence=0.6)
    h.chat()
    assert h.last_record()["difficulty"] == "easy"


def test_fr15_threshold_is_config(h):
    h.upstream.classifier_reply = reply(task_type="summarise", difficulty="easy", confidence=0.7)
    h.set_policy(confidence_threshold=0.8)
    h.chat()
    assert h.last_record()["difficulty"] == "hard"


def test_fr15_hardest_level_stays_put(h):
    h.upstream.classifier_reply = reply(task_type="summarise", difficulty="hard", confidence=0.1)
    h.chat()
    assert h.last_record()["difficulty"] == "hard"


# --- FR-16 / NFR-3: timeout, error or invalid output -> default model --------

def test_fr16_nfr3_classifier_timeout_routes_to_the_default_model(h):
    h.set_policy(classifier={"timeout_ms": 100})
    h.upstream.classifier_delay = 0.5
    response = h.chat()
    assert response.status_code == 200
    assert h.sent()["model"] == STRONG
    record = h.last_record()
    assert (record["cause"], record["detail"]) == ("classifier_failed", "classifier_timeout")
    assert record["routing_ms"] < 400  # gave up at the timeout, did not wait for the answer


def test_fr16_classifier_http_error_routes_to_the_default_model(h):
    h.upstream.classifier_status = 500
    response = h.chat()
    assert response.status_code == 200 and h.sent()["model"] == STRONG
    assert h.last_record()["detail"] == "classifier_error"


def test_fr16_classifier_unreachable_routes_to_the_default_model(h):
    h.upstream.classifier_down = True
    response = h.chat()
    assert response.status_code == 200 and h.sent()["model"] == STRONG
    assert h.last_record()["cause"] == "classifier_failed"


def test_classifier_switched_off_routes_to_the_default_model(h):
    h.set_policy(classifier={"enabled": False})
    h.chat()
    assert h.upstream.classifier_calls == []
    assert h.last_record()["detail"] == "classifier_disabled"


# --- where the classifier runs is config -------------------------------------

def test_classifier_can_be_reached_through_the_litellm_proxy(h):
    h.set_policy(classifier={"base_url": None})
    h.chat()
    call = h.upstream.classifier_calls[-1]
    assert call["headers"]["host"] == "litellm.test"
    assert call["headers"]["authorization"] == "Bearer sk-litellm-service"
    assert h.last_record()["cause"] == "routed"


def test_classifier_endpoint_and_qwen_settings_are_config(h, monkeypatch):
    monkeypatch.setenv("TEST_CLASSIFIER_KEY", "classifier-secret")
    h.set_policy(classifier={
        "api_key_env": "TEST_CLASSIFIER_KEY",
        "system_suffix": "/no_think",
        "extra_body": {"chat_template_kwargs": {"enable_thinking": False}},
    })
    h.chat()
    call = h.upstream.classifier_calls[-1]
    assert call["headers"]["host"] == "classifier.test"
    assert call["headers"]["authorization"] == "Bearer classifier-secret"
    assert call["body"]["chat_template_kwargs"] == {"enable_thinking": False}
    assert call["body"]["messages"][0]["content"].endswith("/no_think")


# --- FR-29 / FR-30: optional signals -----------------------------------------

def test_fr29_signals_are_off_by_default(h):
    assert h.state.config_store.get().policy.signals.routellm.enabled is False
    assert h.state.config_store.get().policy.signals.jev.enabled is False
    h.chat()
    assert h.upstream.jev_calls == []
    assert h.last_record()["signals"] == {}


def test_fr29_signals_switch_on_one_by_one(h, monkeypatch):
    monkeypatch.setattr(h.state.engine.signals.routellm, "score", lambda text, cfg: 0.73)

    h.set_policy(signals={"jev": {"enabled": True}})
    h.chat()
    assert h.last_record()["signals"] == {"jev": {"tier": "premium", "confidence": 0.7}}

    h.set_policy(signals={"jev": {"enabled": False}, "routellm": {"enabled": True}})
    h.chat()
    assert h.last_record()["signals"] == {"routellm_score": 0.73}
    assert len(h.upstream.jev_calls) == 1

    h.set_policy(signals={"jev": {"enabled": True}})
    h.chat()
    assert set(h.last_record()["signals"]) == {"routellm_score", "jev"}
    # The classifier is handed the signals as hints.
    assert "routellm_score" in h.upstream.classifier_calls[-1]["body"]["messages"][1]["content"]


def test_fr30_jev_never_receives_a_private_request(h, monkeypatch):
    monkeypatch.setattr(h.state.engine.signals.routellm, "score", lambda text, cfg: 0.5)
    h.set_policy(classifier={"local": True}, signals={"jev": {"enabled": True}, "routellm": {"enabled": True}})

    h.chat("private text", metadata={"app": "flobrain", "private": True})
    assert h.upstream.jev_calls == []
    assert h.last_record()["signals"] == {"routellm_score": 0.5}  # the local signal still runs

    h.chat("public text")
    assert len(h.upstream.jev_calls) == 1


def test_a_failing_signal_is_left_out_and_does_not_fail_the_request(h, monkeypatch):
    def boom(text, cfg):
        raise RuntimeError("routellm is not installed")

    monkeypatch.setattr(h.state.engine.signals.routellm, "score", boom)
    h.set_policy(signals={"routellm": {"enabled": True}})
    response = h.chat()
    assert response.status_code == 200
    assert h.last_record()["signals"] == {} and h.last_record()["cause"] == "routed"


# --- parsing on its own ------------------------------------------------------

def test_parse_label_accepts_exactly_the_three_fields():
    policy = Policy.model_validate(POLICY)
    label = parse_label('{"task_type": "code_review", "difficulty": "hard", "confidence": 0.82}', policy)
    assert (label.task_type, label.difficulty, label.confidence) == ("code_review", "hard", 0.82)
    with pytest.raises(ClassifierError) as caught:
        parse_label('{"task_type": "code_review", "difficulty": "hard", "confidence": true}', policy)
    assert caught.value.reason == "invalid_output"


def test_rubric_lists_every_task_type_and_difficulty():
    policy = Policy.model_validate(POLICY)
    rubric = build_rubric(policy)
    for name in policy.task_types:
        assert name in rubric
    assert "easy, hard" in rubric


def test_excerpt_gives_the_last_user_turn_first_call_on_the_budget():
    messages = [{"role": "user", "content": "A" * 5000}, {"role": "assistant", "content": "B" * 5000},
                {"role": "user", "content": "C" * 300}]
    excerpt = classifier_excerpt(messages, history_turns=3, max_tokens=100, tokens=TokensCfg())
    assert "C" * 300 in excerpt
    assert len(excerpt) < 500
