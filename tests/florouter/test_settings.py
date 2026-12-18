"""Deployment settings from the environment, and config validation."""
from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from florouter.config import ConfigError, load_config
from florouter.settings import Settings

from .conftest import POLICY, POOL, RULES


def test_settings_read_app_keys_and_litellm_location():
    settings = Settings.from_env({
        "LITELLM_BASE_URL": "http://litellm:4000/",
        "LITELLM_API_KEY": "sk-service",
        "FLOROUTER_APP_KEYS": '{"flobrain": "k1", "n8n": ["k2", "k3"]}',
    })
    assert settings.litellm_base_url == "http://litellm:4000"
    assert settings.upstream_key_mode == "service"  # the default once a service key is set
    assert settings.app_for_key("k1") == "flobrain"
    assert settings.app_for_key("k3") == "n8n"
    assert settings.app_for_key("nope") is None
    assert settings.upstream_key("k1") == "sk-service"


def test_settings_default_to_forwarding_the_callers_key():
    settings = Settings.from_env({"FLOROUTER_APP_KEYS": '{"flobrain": "k1"}'})
    assert settings.upstream_key_mode == "caller"
    assert settings.upstream_key("k1") == "k1"


@pytest.mark.parametrize("raw", ["not json", '["a"]', '{"app": ""}', '{"a": "same", "b": "same"}'])
def test_settings_reject_malformed_app_keys(raw):
    with pytest.raises(ValueError):
        Settings.from_env({"FLOROUTER_APP_KEYS": raw})


def test_settings_reject_an_unknown_key_mode():
    with pytest.raises(ValueError):
        Settings.from_env({"FLOROUTER_UPSTREAM_KEY_MODE": "magic"})


def write_config(tmp_path: Path, *, policy=None, pool=None, rules=None) -> Path:
    for name, data in (("policy.yaml", policy or POLICY), ("pool.yaml", pool or POOL), ("rules.yaml", rules or RULES)):
        (tmp_path / name).write_text(yaml.safe_dump(data), encoding="utf-8")
    return tmp_path


def test_config_loads(tmp_path):
    config = load_config(write_config(tmp_path))
    assert config.policy.default_model == "cloud/strong"
    assert config.model("cloud/cheap").context_window == 8000
    assert config.model("missing") is None


@pytest.mark.parametrize("change, message", [
    ({"default_model": "not/in-pool"}, "not in pool.yaml"),
    ({"quality_bar": 1.5}, "quality_bar"),
    ({"app_label_difficulty": "medium"}, "app_label_difficulty"),
    ({"qualty_bar": 0.9}, "qualty_bar"),  # a typo is an error, not a silently ignored key
])
def test_config_rejects_bad_policy(tmp_path, change, message):
    with pytest.raises(ConfigError, match=message):
        load_config(write_config(tmp_path, policy={**POLICY, **change}))


def test_config_rejects_a_rule_with_no_requirement(tmp_path):
    rules = {"version": 1, "rules": [{"id": "broken", "when": "always"}]}
    with pytest.raises(ConfigError, match="exactly one of"):
        load_config(write_config(tmp_path, rules=rules))


def test_config_rejects_duplicate_models(tmp_path):
    pool = {"version": 1, "models": POOL["models"] + [POOL["models"][0]]}
    with pytest.raises(ConfigError, match="unique"):
        load_config(write_config(tmp_path, pool=pool))


def test_config_reports_a_missing_file(tmp_path):
    with pytest.raises(ConfigError, match="missing config file"):
        load_config(tmp_path)
