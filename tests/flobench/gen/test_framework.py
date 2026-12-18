"""The generator framework: registration, ids, determinism, self-test enforcement."""
import random

import pytest

from flobench import gen
from flobench.gen import Draft, GenerationError, Generator, build_record, item_id, item_rng


def _gen(make):
    return Generator(name="reasoning.test_only", task_type="reasoning", code=9, make=make)


def _draft(answer=42.0, wrong="Answer: 41"):
    return Draft(prompt="What is 6 x 7? End with a line `Answer: <number>`.",
                 grader={"type": "number", "answer": answer}, reference="Answer: 42", wrong=wrong, max_tokens=2000)


def test_item_id_format():
    g = _gen(lambda rng, level: _draft())
    assert item_id(g, 3, 5, "typical") == "reasoning-h-t-9305"
    assert item_id(g, 5, 12, "edge") == "reasoning-h-e-9512"
    assert item_id(g, 1, 0, "typical") == "reasoning-e-t-9100"  # tiers 1-2 are the easy cell


def test_build_record_passes_and_tags():
    g = _gen(lambda rng, level: _draft())
    rec = build_record(g, _draft(), seed=7, level=2, index=0)
    assert rec["difficulty"] == "easy"
    assert rec["tags"][:4] == ["gen:reasoning.test_only", "level:2", "tier:office", "seed:7"]
    assert build_record(g, _draft(), seed=7, level=3, index=0)["difficulty"] == "hard"


def test_self_test_is_enforced():
    g = _gen(lambda rng, level: _draft())
    with pytest.raises(GenerationError):
        build_record(g, _draft(wrong="Answer: 42"), seed=1, level=1, index=0)  # wrong passes


def test_item_rng_is_stable():
    a = item_rng(2026, "x.y", 3, 4).random()
    b = item_rng(2026, "x.y", 3, 4).random()
    c = item_rng(2026, "x.y", 3, 5).random()
    assert a == b and a != c


def test_register_rejects_bad_names():
    with pytest.raises(ValueError):
        gen.register("qa.wrong_prefix", task_type="reasoning", code=1)
    with pytest.raises(ValueError):
        gen.register("reasoning.bad_code", task_type="reasoning", code=0)


def test_register_levels_subset_is_respected(monkeypatch):
    calls = []

    def make(rng, level):
        calls.append(level)
        return _draft()

    monkeypatch.setattr(gen, "_REGISTRY", {})
    monkeypatch.setattr(gen, "discover", lambda: dict(gen._REGISTRY))
    gen.register("reasoning.only_top", task_type="reasoning", code=8, levels=(4, 5))(make)
    recs = gen.build("s", 1)
    assert sorted(calls) == [4, 5]
    assert {r["difficulty"] for r in recs} == {"hard"}
    with pytest.raises(ValueError):
        gen.register("reasoning.bad_levels", task_type="reasoning", code=7, levels=(0,))


def test_per_cell_balances_cells_across_generators(monkeypatch):
    monkeypatch.setattr(gen, "_REGISTRY", {})
    monkeypatch.setattr(gen, "discover", lambda: dict(gen._REGISTRY))
    gen.register("reasoning.a", task_type="reasoning", code=1)(lambda rng, level: _draft())
    gen.register("reasoning.b", task_type="reasoning", code=2, levels=(4, 5))(lambda rng, level: _draft())
    recs = gen.build("s", 1, per_cell=3)
    by_level = {}
    for r in recs:
        by_level.setdefault(int(r["tags"][1][6:]), []).append(r["tags"][0])
    assert all(len(v) == 3 for v in by_level.values()) and sorted(by_level) == [1, 2, 3, 4, 5]
    assert sorted(by_level[4]) == ["gen:reasoning.a", "gen:reasoning.a", "gen:reasoning.b"]
    assert len({r["id"] for r in recs}) == len(recs)
