"""T8.1 (2026-12-19): the shipped judge model is live and never a model FloRouter routes to.

gpt-4o-mini shuts down on 2027-01-14. The judge grader refuses to grade its own model's
answers, so a judge that is also in FloRouter's pool would block scoring that model.
"""
from __future__ import annotations

from pathlib import Path

import yaml

from flobench.config import _ENV, load_settings
from flobench.graders import same_model

ROOT = Path(__file__).resolve().parents[2]


def test_shipped_judge_is_replaced_and_outside_the_router_pool(monkeypatch):
    for env in _ENV.values():
        monkeypatch.delenv(env, raising=False)
    judge = load_settings(ROOT / "flobench" / "config.yaml").judge_model
    assert judge == "openai/gpt-6.1-terra"
    assert not same_model(judge, "openai/gpt-4o-mini")
    pool = yaml.safe_load((ROOT / "florouter" / "config" / "pool.yaml").read_text(encoding="utf-8"))
    for model in pool["models"]:
        assert not same_model(judge, model["name"]), model["name"]
