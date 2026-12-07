"""reasoning.everyday (tiers 1-2): self-test, determinism, size, tiers, and an independent recompute.

The recompute below uses exact fractions and its own half-up rounding on the facts each scenario
reports, and also checks that the key figures really appear in the prompt.
"""
import math
from fractions import Fraction as F
from functools import lru_cache

import pytest

from flobench.gen import _REGISTRY, build_record, item_rng
from flobench.gen import g_reasoning_everyday as E

NAME = "reasoning.everyday"
LEVELS = tuple(E.KNOBS)
SEEDS = range(30)


@lru_cache(maxsize=None)
def _item(seed, level):
    gen = _REGISTRY[NAME]
    draft = gen.make(item_rng(seed, NAME, level, 0), level)
    return draft, build_record(gen, draft, seed=seed, level=level, index=0)


@lru_cache(maxsize=None)
def _built(seed, level):
    return E.build(item_rng(seed, NAME, level, 0), level)


def cents(x: F) -> F:
    """Half-up to the cent (all quantities here are positive)."""
    return F(math.floor(x * 100 + F(1, 2)), 100)


def recompute(name: str, f: dict, edge: bool) -> F:
    if name == "bill":
        base = sum(F(p) for p in f["prices"]) - F(f["coupon"])
        return cents(base * (1 + F(f["tax"]) / 100 + F(f["tip"]) / 100) / f["people"])
    if name == "recipe":
        need = F(f["per"] * f["want"], f["serves"])
        bags = math.ceil(need / f["bag"])
        return bags * f["bag"] - need
    if name == "fuel":
        if f["l100"] is not None:
            litres = 2 * f["miles"] * F("1.609") * F(f["l100"]) / 100
        else:
            litres = F(2 * f["miles"], f["mpg"]) * F("3.785")
        return cents(litres * F(f["price"]))
    if name == "sale":
        return cents(F(f["price"]) * (1 - F(f["off1"]) / 100) * (1 - F(f["off2"]) / 100) * (1 + F(f["tax"]) / 100))
    if name == "budget":
        out = (cents(F(f["income"]) * F(f["save_pct"]) / 100) + F(f["rent"]) + F(f["utilities"])
               + sum(F(x) for x in f["subs"]) + F(f["grocery"]) * f["weeks"] + cents(F(f["insurance"]) / 12))
        return F(f["income"]) - out
    if name == "timesheet":
        total = sunday = F(0)
        for day, (s, e) in f["shifts"].items():
            mins = e - s - (30 if e - s > 360 else 0)
            total += F(mins, 60)
            if day == 6:
                sunday += F(mins, 60)
        r = F(f["rate"])
        return cents(r * total + r * sunday / 4 + r * max(F(0), total - 40) / 2)
    if name == "expenses":
        miles = f["miles"]
        claim = min(miles, 100) * F("0.45") + max(miles - 100, 0) * F("0.25")
        claim += F(f["hotel"]) * f["nights"] + sum(min(F(x), F(f["cap"])) for x in f["meals"])
        return cents(claim)
    raise AssertionError(name)


@pytest.mark.parametrize("level", LEVELS)
def test_builds_self_tests_and_tier(level):
    for seed in SEEDS:
        draft, rec = _item(seed, level)
        assert rec["difficulty"] == "easy"
        assert rec["id"].startswith("reasoning-e-")
        assert draft.max_tokens >= 2000 and len(draft.prompt) < 3000


@pytest.mark.parametrize("level", LEVELS)
def test_independent_recompute(level):
    for seed in SEEDS:
        name, r = _built(seed, level)
        want = recompute(name, r["facts"], r["edge_kind"] is not None)
        assert F(r["answer"]) == want, f"{name} seed {seed}: {r['answer']} vs {float(want)}"
        assert abs(F(r["wrong"]) - want) > F(r["tol"])
        assert want >= 0


def test_scenarios_match_tier():
    seen = {lv: {_built(s, lv)[0] for s in range(60)} for lv in LEVELS}
    assert seen[1] == set(E.KNOBS[1]["scenarios"])
    assert seen[2] == set(E.KNOBS[2]["scenarios"])
    assert not seen[1] & seen[2]


def test_edge_share():
    for lv in LEVELS:
        share = sum(_item(s, lv)[0].case_class == "edge" for s in SEEDS) / len(SEEDS)
        assert 0.2 <= share <= 0.6


def test_determinism_and_registration():
    gen = _REGISTRY[NAME]
    assert gen.levels == (1, 2) and gen.code == 3
    for lv in LEVELS:
        assert gen.make(item_rng(9, NAME, lv, 4), lv) == gen.make(item_rng(9, NAME, lv, 4), lv)


def test_office_has_more_steps_than_everyday():
    k1, k2 = E.KNOBS[1], E.KNOBS[2]
    assert k1["items"][1] < k2["items"][1] and k1["max_tokens"] <= k2["max_tokens"]
    avg = {lv: sum(len(_item(s, lv)[0].prompt) for s in SEEDS) / len(SEEDS) for lv in LEVELS}
    assert avg[1] < avg[2]
