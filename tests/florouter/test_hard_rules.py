"""Hard rules: FR-7 to FR-10 and the privacy guarantees of NFR-8."""
from __future__ import annotations

from pathlib import Path

from florouter.config import ModelSpec, Rule, load_config
from florouter.features import RequestFeatures
from florouter.rules import apply_rules

from .conftest import CHEAP, LOCAL_SMALL, LOCAL_VISION, MID, POOL, STRONG

IMAGE = [
    {"type": "text", "text": "Summarise what is in this picture."},
    {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}},
]
LOCAL = {LOCAL_SMALL, LOCAL_VISION}


def sent_models(h) -> set[str]:
    """Every model named in the last LiteLLM request: the model and its fallbacks."""
    sent = h.sent()
    return {sent["model"], *sent.get("fallbacks", [])}


# --- FR-7: image input goes only to vision-capable models --------------------

def test_fr7_image_request_goes_only_to_vision_models(h):
    response = h.labelled(content=IMAGE)
    assert response.status_code == 200
    # CHEAP is the cheapest passing model but has no vision tag.
    assert h.sent()["model"] == MID
    assert CHEAP not in sent_models(h) and LOCAL_SMALL not in sent_models(h)
    assert "vision_required" in h.last_record()["rule_hits"]


def test_fr7_text_request_does_not_fire_the_vision_rule(h):
    h.labelled()
    assert h.sent()["model"] == CHEAP
    assert h.last_record()["rule_hits"] == []


# --- FR-8: never a model whose context window the request exceeds ------------

def test_fr8_long_request_skips_models_with_small_windows(h):
    long_text = "word " * 9000  # about 11,000 tokens: too big for the 8,000-token models
    response = h.labelled(content=long_text)
    assert response.status_code == 200
    assert h.sent()["model"] == MID
    assert CHEAP not in sent_models(h)
    assert "context_window" in h.last_record()["rule_hits"]


def test_fr8_requested_output_tokens_count_against_the_window(h):
    h.labelled(content="word " * 6000, max_tokens=4000)  # 7,500 in + 4,000 out > 8,000
    assert h.sent()["model"] == MID


def test_fr8_request_too_large_for_every_model_is_refused_by_name(h):
    response = h.labelled(content="word " * 200_000)
    assert response.status_code == 400
    error = response.json()["error"]
    assert error["code"] == "hard_rule_refused"
    assert "context_window" in error["message"]
    assert h.upstream.chat_calls == []


# --- FR-9 / NFR-8: private requests go only to local models ------------------

def test_fr9_private_request_goes_only_to_local_models(h):
    response = h.labelled(metadata={"private": True})
    assert response.status_code == 200
    assert h.sent()["model"] == LOCAL_VISION  # the only local model that passes the bar
    assert sent_models(h) <= LOCAL
    assert response.headers["x-florouter-cause"] == "routed"
    assert "private_local_only" in h.last_record()["rule_hits"]


def test_fr9_private_flag_is_accepted_as_a_string(h):
    h.labelled(metadata={"private": "true"})
    assert sent_models(h) <= LOCAL


def test_nfr8_default_model_is_never_a_fallback_for_a_private_request(h):
    h.labelled(metadata={"private": True})
    assert STRONG not in h.sent().get("fallbacks", [])


def test_nfr8_private_fallback_uses_a_local_model_when_the_default_is_not_local(h):
    # code_review/hard has no passing model, which normally means the (cloud) default.
    response = h.labelled(task="code_review", difficulty="hard", metadata={"private": True})
    assert response.status_code == 200
    assert sent_models(h) <= LOCAL
    record = h.last_record()
    assert record["cause"] == "no_passing_model"
    assert "default_model_blocked_by_rule" in record["detail"]


def test_nfr8_private_request_naming_a_cloud_model_is_refused(h):
    response = h.chat(model=STRONG, metadata={"app": "flobrain", "private": True})
    assert response.status_code == 400
    assert "private_local_only" in response.json()["error"]["message"]
    assert h.upstream.chat_calls == []


def test_nfr8_private_request_naming_an_unknown_model_is_refused(h):
    response = h.chat(model="vendor/unknown", metadata={"app": "flobrain", "private": True})
    assert response.status_code == 400
    assert h.upstream.chat_calls == []


def test_nfr8_private_request_naming_a_local_model_is_forwarded(h):
    response = h.chat(model=LOCAL_SMALL, metadata={"app": "flobrain", "private": True})
    assert response.status_code == 200
    assert h.sent()["model"] == LOCAL_SMALL


def test_nfr8_private_request_under_bypass_stays_local(h):
    h.set_policy(bypass=True)
    response = h.labelled(metadata={"private": True})
    assert response.status_code == 200
    assert sent_models(h) <= LOCAL
    assert h.last_record()["cause"] == "bypass"


def test_nfr8_private_request_is_refused_when_the_pool_has_no_local_model(h):
    h.set_pool([m for m in POOL["models"] if "local" not in m["tags"]])
    response = h.labelled(metadata={"private": True})
    assert response.status_code == 400
    assert "private_local_only" in response.json()["error"]["message"]
    assert h.upstream.chat_calls == []


def test_nfr8_private_text_is_never_sent_to_a_classifier_that_is_not_local(h):
    response = h.chat("PRIVATE-MARKER salary review notes", metadata={"app": "flobrain", "private": True})
    assert response.status_code == 200
    assert h.upstream.classifier_calls == []
    assert sent_models(h) <= LOCAL
    record = h.last_record()
    assert record["cause"] == "classifier_failed"
    assert "classifier_not_local_for_private_request" in record["detail"]


def test_private_request_may_use_a_local_classifier(h):
    h.set_policy(classifier={"local": True})
    h.chat("private note", metadata={"app": "flobrain", "private": True})
    assert len(h.upstream.classifier_calls) == 1
    assert sent_models(h) <= LOCAL


# --- FR-10: rules live in a versioned file and run before any model call -----

def test_fr10_refusal_names_the_rule_and_calls_no_model(h):
    h.set_pool([m for m in POOL["models"] if "vision" not in m["tags"]] + [
        {"name": STRONG, "tags": [], "context_window": 128000}])
    response = h.labelled(content=IMAGE)
    assert response.status_code == 400
    assert "vision_required" in response.json()["error"]["message"]
    assert response.headers["x-florouter-cause"] == "rule_refused"
    assert h.upstream.chat_calls == [] and h.upstream.classifier_calls == []
    record = h.last_record()
    assert record["cause"] == "rule_refused" and record["chosen_model"] is None


def test_fr10_rules_come_from_a_versioned_file_and_the_version_is_logged(h):
    h.labelled()
    assert h.last_record()["config_versions"] == {
        "rules": "test-rules", "policy": "test-policy", "pool": "test-pool"}


def test_fr10_shipped_rules_file_holds_the_three_srs_rules():
    config = load_config(Path(__file__).resolve().parents[2] / "florouter" / "config")
    rules = {r.id: r for r in config.rules.rules}
    assert rules["vision_required"].require_tag == "vision"          # FR-7
    assert rules["context_window"].require == "fits_context"         # FR-8
    assert rules["private_local_only"].require_tag == "local"        # FR-9
    assert rules["private_local_only"].always_enforced is True
    assert config.rules.version is not None
    assert config.policy.litellm.banned_versions == ["1.82.7", "1.82.8"]  # NFR-6


# --- the rule engine on its own ----------------------------------------------

def _feats(**overrides) -> RequestFeatures:
    base = dict(model="auto", app="a", conversation_id=None, task_type=None, difficulty=None,
                private=False, has_image=False, est_input_tokens=100, max_output_tokens=100, stream=False)
    base.update(overrides)
    return RequestFeatures(**base)


def test_rules_apply_in_order_and_report_the_blocking_rule():
    models = [ModelSpec(name="a", tags=["local"], context_window=1000),
              ModelSpec(name="b", tags=["vision"], context_window=1000)]
    rules = [Rule(id="private", when="private", require_tag="local"),
             Rule(id="vision", when="has_image", require_tag="vision")]
    outcome = apply_rules(rules, models, _feats(private=True, has_image=True))
    assert outcome.allowed == []
    assert outcome.rule_hits == ["private", "vision"]
    assert outcome.blocked_by == "vision"


def test_always_enforced_filter_skips_ordinary_rules():
    models = [ModelSpec(name="a", tags=[], context_window=10)]
    rules = [Rule(id="ctx", when="always", require="fits_context"),
             Rule(id="private", when="private", require_tag="local", always_enforced=True)]
    assert apply_rules(rules, models, _feats(), only_always_enforced=True).allowed == models
    assert apply_rules(rules, models, _feats()).allowed == []
