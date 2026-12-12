"""Routing modes: a request picks a mode with metadata.mode; the mode overrides routing knobs only."""
from __future__ import annotations

from datetime import datetime, timezone

import pytest

from florouter.config import ConfigError, ModeCfg, Policy, load_config
from florouter.policy import lookup
from florouter.score_table import ScoreRow, ScoreTable

from .conftest import CHEAP, LOCAL_SMALL, LOCAL_VISION, MID, POLICY, STRONG

MODES = {
    "balanced": {},
    "eco": {"quality_bar": 0.75, "quality_bar_overrides": {}, "min_items": 0, "alt_task_rule": "primary",
            "confidence_threshold": 0.0, "hard_threshold": 0.6},
}


@pytest.fixture
def hm(h):
    h.set_policy(mode="balanced", modes=MODES)
    return h


def test_no_mode_uses_the_policy_default_and_logs_it(hm):
    r = hm.labelled("code_review", "easy")
    assert r.status_code == 200
    assert hm.sent()["model"] == MID  # CHEAP (0.80) is under the 0.85 bar
    assert hm.last_record()["mode"] == "balanced"


def test_eco_mode_applies_its_bar_to_that_request(hm):
    r = hm.labelled("code_review", "easy", metadata={"mode": "eco"})
    assert r.status_code == 200
    assert hm.sent()["model"] == CHEAP  # 0.80 clears eco's 0.75 bar
    assert hm.last_record()["mode"] == "eco"


def test_mode_name_is_case_insensitive(hm):
    hm.labelled("code_review", "easy", metadata={"mode": " ECO "})
    assert hm.sent()["model"] == CHEAP
    assert hm.last_record()["mode"] == "eco"


def test_overrides_hold_only_for_the_request_that_asked(hm):
    hm.labelled("code_review", "easy", metadata={"mode": "eco"})
    assert hm.sent()["model"] == CHEAP
    hm.labelled("code_review", "easy")
    assert hm.sent()["model"] == MID
    assert hm.state.config_store.get().policy.quality_bar == 0.85


def test_unknown_mode_is_a_400_naming_the_valid_modes(hm):
    calls = len(hm.upstream.chat_calls)
    r = hm.labelled("code_review", "easy", metadata={"mode": "turbo"})
    assert r.status_code == 400
    error = r.json()["error"]
    assert error["code"] == "invalid_mode" and error["param"] == "metadata.mode"
    assert "balanced" in error["message"] and "eco" in error["message"]
    assert len(hm.upstream.chat_calls) == calls


def test_without_modes_only_the_default_mode_exists(h):
    assert h.labelled("summarise", "easy", metadata={"mode": "balanced"}).status_code == 200
    assert h.last_record()["mode"] == "balanced"
    assert h.labelled("summarise", "easy", metadata={"mode": "eco"}).status_code == 400


def test_privacy_is_identical_in_eco(hm):
    # CHEAP passes summarise/easy and is the cheapest model, but the request is private.
    r = hm.labelled("summarise", "easy", metadata={"mode": "eco", "private": True})
    assert r.status_code == 200
    assert hm.sent()["model"] == LOCAL_VISION
    assert set(hm.sent().get("fallbacks", [])) <= {LOCAL_SMALL, LOCAL_VISION}
    assert "private_local_only" in hm.last_record()["rule_hits"]


def test_private_false_routes_normally_in_every_mode(hm):
    for mode in ("balanced", "eco"):
        hm.labelled("summarise", "easy", metadata={"mode": mode, "private": "false"})
        assert hm.sent()["model"] == CHEAP
        assert "private_local_only" not in hm.last_record()["rule_hits"]


def test_eco_min_items_override(hm):
    hm.set_policy(min_items=100)  # the test table has 50 items per row
    hm.labelled("code_review", "easy")
    assert hm.last_record()["cause"] == "no_passing_model"
    hm.labelled("code_review", "easy", metadata={"mode": "eco"})
    assert hm.last_record()["cause"] == "routed" and hm.sent()["model"] == CHEAP


def test_suggest_honours_the_mode(hm):
    headers = {"authorization": "Bearer key-flobrain"}
    body = {"task_type": "code_review", "difficulty": "easy"}
    plain = hm.client.post("/v1/route/suggest", json=body, headers=headers).json()
    assert plain["mode"] == "balanced" and plain["pick"] == MID and plain["quality_bar"] == 0.85
    eco = hm.client.post("/v1/route/suggest", json={**body, "mode": "eco"}, headers=headers).json()
    assert eco["mode"] == "eco" and eco["pick"] == CHEAP and eco["quality_bar"] == 0.75
    meta = hm.client.post("/v1/route/suggest", json={**body, "metadata": {"mode": "eco"}}, headers=headers).json()
    assert meta["mode"] == "eco" and meta["pick"] == CHEAP
    bad = hm.client.post("/v1/route/suggest", json={**body, "mode": "turbo"}, headers=headers)
    assert bad.status_code == 400 and bad.json()["error"]["code"] == "invalid_mode"


def test_ready_lists_the_modes(hm):
    modes = hm.client.get("/ready").json()["modes"]
    assert modes["default"] == "balanced"
    assert set(modes["available"]) == {"balanced", "eco"}
    assert modes["available"]["eco"]["quality_bar"] == 0.75


# --- the effective policy ------------------------------------------------------

def _policy(**changes) -> Policy:
    return Policy.model_validate({**POLICY, "quality_bar_overrides": {"code_review": 0.9}, **changes})


def test_for_mode_applies_overrides_and_keeps_the_rest():
    base = _policy(mode="balanced", modes=MODES)
    eco = base.for_mode("eco")
    assert eco.mode == "eco" and eco.quality_bar == 0.75 and eco.quality_bar_overrides == {}
    assert eco.classifier.hard_threshold == 0.6 and base.classifier.hard_threshold == 0.3
    assert eco.alt_task_rule == "primary" and eco.confidence_threshold == 0.0
    assert eco.default_model == base.default_model and eco.task_types == base.task_types
    assert base.for_mode("balanced").quality_bar_overrides == {"code_review": 0.9}
    with pytest.raises(KeyError):
        base.for_mode("turbo")


def test_default_mode_must_be_listed():
    with pytest.raises(ValueError):
        _policy(mode="eco", modes={"balanced": {}})


def test_mode_rejects_unknown_knobs():
    with pytest.raises(ValueError):
        ModeCfg.model_validate({"default_model": "x"})
    with pytest.raises(ValueError):
        _policy(modes={"balanced": {"app_label_difficulty": "medium"}})


def test_shipped_policy_files_load_with_both_modes():
    from pathlib import Path
    root = Path(__file__).resolve().parents[2]
    config = load_config(root / "florouter" / "config")
    assert config.policy.mode == "balanced" and set(config.policy.mode_names) == {"balanced", "eco", "max"}
    assert config.for_mode("eco").policy.quality_bar == 0.75
    assert config.for_mode("max").policy.pick == "best" and config.policy.pick == "cheapest"
    assert config.policy.mode_aliases == {"normal": "balanced"}


def test_demo_policy_file_loads_with_both_modes(tmp_path):
    """The demo base file is git-ignored and not shipped: checked only where it exists."""
    from pathlib import Path
    import shutil
    root = Path(__file__).resolve().parents[2]
    demo_policy = root / "demo" / "catalog" / "policy.base.yaml"
    if not demo_policy.is_file():
        pytest.skip("demo/ is not shipped")
    config = load_config(root / "florouter" / "config")
    shutil.copy(demo_policy, tmp_path / "policy.yaml")
    for name in ("rules.yaml", "pool.yaml"):
        shutil.copy(root / "florouter" / "config" / name, tmp_path / name)
    text = (tmp_path / "policy.yaml").read_text(encoding="utf-8").replace("sim/gpt-5", config.policy.default_model)
    (tmp_path / "policy.yaml").write_text(text, encoding="utf-8")
    demo = load_config(tmp_path)
    assert demo.for_mode("eco").policy.quality_bar_overrides == {}
    assert demo.for_mode("balanced").policy == demo.policy.model_copy(update={"mode": "balanced"})


def test_bad_mode_fails_the_config_load(tmp_path):
    import yaml
    from .conftest import POOL, RULES
    for name, data in (("rules.yaml", RULES), ("pool.yaml", POOL)):
        (tmp_path / name).write_text(yaml.safe_dump(data), encoding="utf-8")
    (tmp_path / "policy.yaml").write_text(
        yaml.safe_dump({**POLICY, "modes": {"balanced": {}, "eco": {"quality_bar": 2}}}), encoding="utf-8")
    with pytest.raises(ConfigError):
        load_config(tmp_path)


def test_alt_task_rule_primary_ignores_the_second_task():
    now = datetime.now(timezone.utc)

    def row(task, model, rate, cost):
        return ScoreRow(task_type=task, difficulty="easy", model=model, pass_rate=rate, n_items=50,
                        cost_per_request_usd=cost, tested_at=now)

    table = ScoreTable.from_rows([
        row("summarise", CHEAP, 0.90, 0.001), row("summarise", STRONG, 0.99, 0.01),
        row("code_review", CHEAP, 0.50, 0.001), row("code_review", STRONG, 0.99, 0.01),
    ])
    both = _policy(quality_bar_overrides={})
    primary = both.model_copy(update={"alt_task_rule": "primary"})
    allowed = [CHEAP, STRONG]
    assert lookup(table, "summarise", "easy", allowed, both, alt_task_type="code_review").chosen == STRONG
    result = lookup(table, "summarise", "easy", allowed, primary, alt_task_type="code_review")
    assert result.chosen == CHEAP and "alt_task_type_ignored" in result.detail
