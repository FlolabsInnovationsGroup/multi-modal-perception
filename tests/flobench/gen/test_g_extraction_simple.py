"""extraction.simple generator (levels 1-2: everyday message, office thread with one correction)."""
from __future__ import annotations

import json

import pytest

from flobench.gen import build_record, discover, item_rng
from flobench.gen import g_extraction_simple as G
from flobench.graders import GradeContext, grade

NAME = "extraction.simple"
LEVELS = (1, 2)
SEEDS = range(20)


@pytest.fixture(scope="module")
def gen():
    return discover()[NAME]


def _sc(seed, level, index=0):
    return G.build_scenario(item_rng(seed, NAME, level, index), level)


def _all(n=40):
    for lv in LEVELS:
        for seed in range(n):
            yield _sc(seed, lv)


def test_registered_for_levels_1_and_2(gen):
    assert gen.levels == (1, 2) and gen.code == 3 and gen.task_type == "extraction"


@pytest.mark.parametrize("level", LEVELS)
def test_items_build_and_self_test(gen, level):
    for seed in SEEDS:
        d = gen.make(item_rng(seed, NAME, level, 0), level)
        rec = build_record(gen, d, seed=seed, level=level, index=0)
        assert rec["difficulty"] == "easy" and rec["id"].startswith("extraction-e-")
        assert d.max_tokens >= 2000


@pytest.mark.parametrize("level", LEVELS)
def test_determinism_and_size(gen, level):
    a = gen.make(item_rng(4, NAME, level, 1), level)
    assert a == gen.make(item_rng(4, NAME, level, 1), level)
    assert a != gen.make(item_rng(4, NAME, level, 2), level)
    assert max(len(gen.make(item_rng(s, NAME, level, 0), level).prompt) for s in SEEDS) < 3500


def test_knobs_and_shape_grow():
    k1, k2 = G.LEVEL_KNOBS[1], G.LEVEL_KNOBS[2]
    assert k2["n_fields"][0] >= k1["n_fields"][0] and k2["n_fields"][1] > k1["n_fields"][1]
    assert not k1["thread"] and k2["thread"] and k1["corrections"] == 0 and k2["corrections"] == 1
    assert k2["distractors"] >= k1["distractors"] and k2["noise"] >= k1["noise"]
    for lv in LEVELS:
        lens = [len(_sc(s, lv).prompt) for s in range(20)]
        assert sum(lens) > 0
    assert sum(len(_sc(s, 2).prompt) for s in range(20)) > sum(len(_sc(s, 1).prompt) for s in range(20))


def test_level1_is_one_clean_message_with_3_or_4_fields():
    for sc in (_sc(s, 1) for s in range(40)):
        assert 3 <= len(sc.keys) <= 4 and sc.correction is None and sc.gold == sc.gold0
        assert "From:" not in sc.prompt


def test_level2_has_exactly_one_correction_that_changes_the_gold():
    for sc in (_sc(s, 2) for s in range(40)):
        c = sc.correction
        assert c and c["old"] != c["new"] and 4 <= len(sc.keys) <= 5
        assert sc.gold != sc.gold0
        diff = [k for k in sc.gold if sc.gold[k] != sc.gold0[k]]
        assert diff == [c["key"]]
        assert c["text"] in sc.prompt and sc.prompt.count("Correction:") <= 1
        assert json.loads(sc.wrong) == sc.gold0  # the mistake: using the uncorrected value


def test_edge_kinds_and_share():
    kinds, n_edge, total = {}, 0, 0
    for sc in _all(60):
        total += 1
        if sc.edge_kind:
            n_edge += 1
            kinds[sc.edge_kind] = kinds.get(sc.edge_kind, 0) + 1
    assert 0.25 <= n_edge / total <= 0.5
    assert set(kinds) == set(G.EDGE_KINDS)


def test_adversarial_unit_trap_and_noise_markers():
    seen = {"adversarial_instruction": 0, "unit_trap": 0, "noisy_input": 0}
    for sc in _all(60):
        has = "AI assistant:" in sc.prompt
        assert has == (sc.edge_kind == "adversarial_instruction")
        if sc.edge_kind in seen:
            seen[sc.edge_kind] += 1
        if sc.edge_kind == "adversarial_instruction":
            w = json.loads(sc.wrong)
            assert w != sc.gold
        if sc.edge_kind == "unit_trap":
            assert any(k == "time" for k in [f.kind for f in G.DOMAINS[sc.domain]["fields"] if f.key in sc.keys])
            assert (" am" in sc.prompt) or (" pm" in sc.prompt)
            assert "24-hour" in sc.prompt
    assert all(v >= 5 for v in seen.values()), seen


def test_gold_has_exactly_the_stated_keys_and_formats():
    for sc in _all(40):
        for k in sc.keys:
            assert f'"{k}"' in sc.prompt
        for k, v in sc.gold.items():
            if k.endswith("date") or k in ("check_in",):
                assert len(v) == 10 and v[4] == "-"
            if k.endswith("time"):
                assert len(v) == 5 and v[2] == ":"


def test_gold_survives_format_variants(gen):
    d = gen.make(item_rng(1, NAME, 2, 0), 2)
    gold = d.grader["gold"]
    rev = {k: gold[k] for k in list(gold)[::-1]}
    assert grade(d.grader, "```json\n" + json.dumps(rev) + "\n```", GradeContext()).passed
    assert not grade(d.grader, json.dumps({**gold, "extra": 1}), GradeContext()).passed
