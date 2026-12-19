"""T8.1 (2026-12-19): openai/gpt-6-luna in the shipped pool, for requests on a user's own key.

Uses the shipped config and score table; no model is called. The new model must show up in
/v1/route/suggest, but change nothing the router picks until FloBench scores it (FR-5).
"""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

from florouter.config import load_config
from florouter.score_table import ScoreTable, parse_rows
from florouter.suggest import NOT_SCORED, rank_models

ROOT = Path(__file__).resolve().parents[2]
LUNA = "openai/gpt-6-luna"
# A day after the shipped scores were measured (4 Dec 2026), so none of them is stale.
NOW = datetime(2026, 12, 5, tzinfo=timezone.utc)


def _shipped():
    config = load_config(ROOT / "florouter" / "config")
    text = (ROOT / "florouter" / "data" / "score_table.json").read_text(encoding="utf-8")
    return config, ScoreTable.from_rows(parse_rows(text, is_csv=False))


def test_luna_is_last_in_the_shipped_pool_with_its_published_facts():
    config, _ = _shipped()
    spec = config.pool.models[-1]
    assert spec.name == LUNA
    assert [m.name for m in config.pool.models].count(LUNA) == 1
    assert "vision" in spec.tags and "local" not in spec.tags
    assert spec.context_window == 1_050_000


def test_unscored_luna_is_listed_but_never_picked_in_any_mode():
    config, table = _shipped()
    assert LUNA not in {row.model for row in table.rows}
    checked = 0
    for mode in config.policy.mode_names:
        moded = config.for_mode(mode)
        for task in moded.policy.task_types:
            for difficulty in moded.policy.difficulties:
                ranked = rank_models(table, moded, task, difficulty, now=NOW)
                luna = [s for s in ranked["suggestions"] if s["model"] == LUNA]
                assert len(luna) == 1 and luna[0]["status"] == NOT_SCORED, (mode, task, difficulty)
                assert LUNA not in (ranked["pick"], ranked["runner_up"]), (mode, task, difficulty)
                checked += 1
    assert checked > 0
