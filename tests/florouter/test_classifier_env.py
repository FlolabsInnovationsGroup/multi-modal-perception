"""The classifier chosen per deployment: FLOROUTER_CLASSIFIER_* overrides, the
retry without optional fields for providers that reject them, and /ready."""
from __future__ import annotations

import json

import pytest

from florouter.config import load_config
from florouter.settings import Settings

from .conftest import CLASSIFIER_MODEL, STRONG
from .test_settings import write_config

API_ENV = {
    "FLOROUTER_CLASSIFIER_MODEL": "groq/llama-3.1-8b-instant",
    "FLOROUTER_CLASSIFIER_BASE_URL": "https://api.example.test/openai/v1",
    "FLOROUTER_CLASSIFIER_API_KEY_ENV": "CLASSIFIER_TEST_KEY",
    "FLOROUTER_CLASSIFIER_LOCAL": "false",
    "FLOROUTER_CLASSIFIER_LOGPROBS": "on",
    "FLOROUTER_CLASSIFIER_TIMEOUT_MS": "2500",
}


def overrides(env: dict) -> dict:
    return dict(Settings.from_env(env).classifier_overrides)


# --- overrides ---------------------------------------------------------------

def test_each_override_replaces_its_policy_field(tmp_path):
    cfg = load_config(write_config(tmp_path), overrides(API_ENV)).policy.classifier
    assert cfg.model == "groq/llama-3.1-8b-instant"
    assert cfg.base_url == "https://api.example.test/openai/v1"
    assert cfg.api_key_env == "CLASSIFIER_TEST_KEY"
    assert cfg.local is False
    assert cfg.use_logprobs is True
    assert cfg.timeout_ms == 2500


def test_unset_or_empty_variables_keep_the_policy_values(tmp_path):
    env = {name: "" for name in API_ENV if name != "FLOROUTER_CLASSIFIER_BASE_URL"}
    assert overrides(env) == {}
    cfg = load_config(write_config(tmp_path), overrides(env)).policy.classifier
    assert (cfg.model, cfg.base_url, cfg.timeout_ms) == (CLASSIFIER_MODEL, "http://classifier.test/v1", 1000)


def test_empty_base_url_means_the_litellm_proxy(make_harness):
    h = make_harness(classifier_overrides=overrides({"FLOROUTER_CLASSIFIER_BASE_URL": ""}))
    h.chat()
    assert h.upstream.classifier_calls[-1]["headers"]["host"] == "litellm.test"
    assert h.client.get("/ready").json()["classifier"]["via"] == "litellm"


def test_local_override_lets_private_text_reach_the_classifier(make_harness):
    h = make_harness(classifier_overrides=overrides({"FLOROUTER_CLASSIFIER_LOCAL": "true"}))
    h.chat(metadata={"app": "flobrain", "private": True})
    assert len(h.upstream.classifier_calls) == 1


@pytest.mark.parametrize("name, value", [
    ("FLOROUTER_CLASSIFIER_BASE_URL", "localhost:11434/v1"),
    ("FLOROUTER_CLASSIFIER_BASE_URL", "ftp://host/v1"),
    ("FLOROUTER_CLASSIFIER_BASE_URL", "https://user:test-provider-key-redacted@host/v1"),
    ("FLOROUTER_CLASSIFIER_API_KEY_ENV", "test-provider-key-redacted"),
    ("FLOROUTER_CLASSIFIER_LOCAL", "maybe"),
    ("FLOROUTER_CLASSIFIER_LOGPROBS", "2"),
    ("FLOROUTER_CLASSIFIER_TIMEOUT_MS", "fast"),
    ("FLOROUTER_CLASSIFIER_TIMEOUT_MS", "0"),
    ("FLOROUTER_CLASSIFIER_TIMEOUT_MS", "1.5"),
])
def test_bad_values_fail_at_startup_with_the_variable_named(name, value):
    with pytest.raises(ValueError, match=name) as error:
        Settings.from_env({name: value})
    assert "test-provider-key-redacted" not in str(error.value)  # a misplaced secret is never echoed


def test_overrides_survive_a_policy_hot_reload(make_harness):
    env = {"FLOROUTER_CLASSIFIER_MODEL": "ollama/qwen3:4b", "FLOROUTER_CLASSIFIER_TIMEOUT_MS": "1500"}
    h = make_harness(classifier_overrides=overrides(env))
    h.set_policy(version="test-policy-2", classifier={"model": "edited-in-file", "timeout_ms": 900, "max_output_tokens": 40})
    config = h.state.config_store.get()
    assert config.versions["policy"] == "test-policy-2"
    cfg = config.policy.classifier
    assert (cfg.model, cfg.timeout_ms) == ("ollama/qwen3:4b", 1500)
    assert cfg.max_output_tokens == 40  # fields without an override still follow the file
    assert config.for_mode(config.policy.mode).policy.classifier.model == "ollama/qwen3:4b"


# --- providers without log-probabilities or extra_body -----------------------

EXTRAS = {"use_logprobs": True, "extra_body": {"chat_template_kwargs": {"enable_thinking": False}}}


@pytest.mark.parametrize("status", [400, 422])
def test_rejected_extras_are_retried_once_without_them_and_remembered(h, status):
    h.set_policy(classifier=EXTRAS)
    h.upstream.classifier_rejects = {"logprobs"}
    h.upstream.classifier_reject_status = status

    assert h.chat("first prompt").status_code == 200
    first, retry = (c["body"] for c in h.upstream.classifier_calls)
    assert {"logprobs", "top_logprobs", "chat_template_kwargs"} <= set(first)
    assert not {"logprobs", "top_logprobs", "chat_template_kwargs"} & set(retry)
    assert h.last_record()["cause"] == "routed"  # the plain label is used

    h.chat("second prompt")  # remembered: no rejected call first
    assert len(h.upstream.classifier_calls) == 3
    assert "logprobs" not in h.upstream.classifier_calls[-1]["body"]
    ready = h.client.get("/ready").json()["classifier"]
    assert ready["logprobs"] is True
    assert ready["logprobs_unsupported"] is True and ready["extra_body_unsupported"] is True


def test_a_request_without_extras_is_not_retried(h):
    h.upstream.classifier_status = 400
    h.chat()
    assert len(h.upstream.classifier_calls) == 1
    assert h.last_record()["detail"] == "classifier_error"


def test_a_bad_request_that_is_not_about_extras_is_not_remembered(h):
    h.set_policy(classifier=EXTRAS)
    h.upstream.classifier_status = 400  # the plain retry fails too
    h.chat()
    assert len(h.upstream.classifier_calls) == 2
    assert h.last_record()["detail"] == "classifier_error"
    assert h.client.get("/ready").json()["classifier"]["logprobs_unsupported"] is False


@pytest.mark.parametrize("status", [401, 429, 500, 503])
def test_other_errors_are_never_retried(h, status):
    h.set_policy(classifier=EXTRAS)
    h.upstream.classifier_status = status
    h.chat()
    assert len(h.upstream.classifier_calls) == 1
    assert h.sent()["model"] == STRONG


def test_a_timeout_is_not_retried_and_goes_to_the_default_model(h):
    h.set_policy(classifier={**EXTRAS, "timeout_ms": 100})
    h.upstream.classifier_delay = 0.5
    h.chat()
    assert len(h.upstream.classifier_calls) == 1
    assert (h.last_record()["detail"], h.sent()["model"]) == ("classifier_timeout", STRONG)
    assert h.client.get("/ready").json()["classifier"]["logprobs_unsupported"] is False


# --- /ready ------------------------------------------------------------------

def test_ready_shows_the_effective_classifier_and_no_secrets(make_harness, monkeypatch):
    monkeypatch.setenv("CLASSIFIER_TEST_KEY", "test-provider-key-redacted")
    env = {**API_ENV, "FLOROUTER_CLASSIFIER_MODEL": "openai/gpt-4o-mini"}
    h = make_harness(classifier_overrides=overrides(env))
    ready = h.client.get("/ready").json()
    assert ready["classifier"] == {
        "enabled": True,
        "model": "openai/gpt-4o-mini",
        "via": "api.example.test",
        "local": False,
        "logprobs": True,
        "logprobs_unsupported": False,
        "extra_body_unsupported": False,
        "timeout_ms": 2500,
    }
    text = json.dumps(ready)
    for secret in ("test-provider-key-redacted", "sk-litellm-service", "key-flobrain", "CLASSIFIER_TEST_KEY", "/openai/v1"):
        assert secret not in text
