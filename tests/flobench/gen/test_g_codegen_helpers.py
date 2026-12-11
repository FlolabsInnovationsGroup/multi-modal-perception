"""code_generation.helpers (tiers 1-2): sandbox self-test, determinism, sizes, answer-key checks."""
from __future__ import annotations

import datetime as dt
import functools
import re
from decimal import ROUND_HALF_UP, Decimal

import pytest

from flobench.gen import LEVEL_DIFFICULTY, build_record, discover, item_rng
from flobench.gen import g_codegen_helpers as mod
from flobench.gen.g_codegen_util import compile_entry, plain
from flobench.sandbox import same

NAME = "code_generation.helpers"
LEVELS = (1, 2)
N = 20


def _gen():
    return discover()[NAME]


@functools.lru_cache(maxsize=None)
def _draft(level: int, index: int, seed: int = 2026):
    return _gen().make(item_rng(seed, NAME, level, index), level)


def _code(block: str) -> str:
    m = re.search(r"```python\n(.*?)```", block, re.S)
    assert m
    return m.group(1)


def _results(draft):
    entry = draft.grader["entry"]
    ref = compile_entry(_code(draft.reference), entry)
    wrong = compile_entry(_code(draft.wrong), entry)
    ref_ok, wrong_ok = [], []
    for t in draft.grader["tests"]:
        ref_ok.append(same(plain(eval(t["call"], {entry: ref})), t["expect"]))
        try:
            wrong_ok.append(same(plain(eval(t["call"], {entry: wrong})), t["expect"]))
        except Exception:
            wrong_ok.append(False)
    return ref_ok, wrong_ok


def test_registered_tiers_match_knob_table():
    assert _gen().levels == tuple(mod.LEVELS) == LEVELS


@pytest.mark.parametrize("level", LEVELS)
def test_build_record_selftest_in_sandbox(level):
    g = _gen()
    for i in range(5):
        rec = build_record(g, _draft(level, i), seed=2026, level=level, index=i)
        assert rec["difficulty"] == LEVEL_DIFFICULTY[level] == "easy"
        assert rec["id"].startswith("code_generation-e-")


@pytest.mark.parametrize("level", LEVELS)
def test_reference_agrees_with_expected_and_wrong_fails(level):
    for i in range(N):
        ref_ok, wrong_ok = _results(_draft(level, i))
        assert all(ref_ok), (level, i)
        assert not all(wrong_ok), (level, i)


@pytest.mark.parametrize("level", LEVELS)
def test_model_and_source_agree(level):
    kn = mod.LEVELS[level]
    for i in range(6):
        rng = item_rng(99, NAME, level, i)
        for cls in mod.POOLS[level]:
            dom = cls(rng, level, kn, None)
            fn = compile_entry(dom.source(), dom.entry)
            for args in dom.boundary_args(rng, 1) + [dom.random_args(rng) for _ in range(25)]:
                assert same(plain(fn(*args)), plain(dom.run(args))), (cls.__name__, args)


def test_tier_content():
    """Tier 1 items are everyday helpers, tier 2 items are office automation."""
    t1 = {t for i in range(N) for t in _draft(1, i).tags if t.startswith("domain:")}
    t2 = {t for i in range(N) for t in _draft(2, i).tags if t.startswith("domain:")}
    assert t1 == {"domain:average", "domain:tidy_name", "domain:split_bill"}
    assert t2 == {"domain:clean_row", "domain:add_business_days", "domain:mask_email", "domain:slugify"}


def test_determinism():
    for level in LEVELS:
        assert _gen().make(item_rng(7, NAME, level, 1), level) == _gen().make(item_rng(7, NAME, level, 1), level)


def test_prompt_size_and_format():
    for level in LEVELS:
        for i in range(N):
            d = _draft(level, i)
            assert len(d.prompt) <= 4000
            assert d.max_tokens >= 2000
            assert "one python code block" in d.prompt
            for t in d.grader["tests"]:
                assert t["call"] not in d.prompt


def test_edge_items():
    kinds = set()
    n_edge = 0
    for level in LEVELS:
        for i in range(30):
            d = _draft(level, i)
            if d.case_class == "edge":
                n_edge += 1
                kinds.add(d.edge_kind)
                want = {"trivial_or_empty": "empty", "noisy_input": "noisy", "boundary": "obo",
                        "numeric_precision": "rounding"}[d.edge_kind]
                assert f"wrong:{want}" in d.tags
    assert {"trivial_or_empty", "noisy_input", "boundary"} <= kinds
    assert 12 <= n_edge <= 40


def test_business_days_independent():
    """Recompute the business-day answer by counting forward with a calendar list."""
    rng = item_rng(1, NAME, 2, 0)
    for _ in range(40):
        dom = mod.BusinessDays(rng, 2, mod.LEVELS[2], None)
        start, n, hol = dom.random_args(rng)
        d0 = dt.date.fromisoformat(start)
        days = [d0 + dt.timedelta(days=k) for k in range(1, 200)]
        biz = [d for d in days if d.weekday() not in dom.weekend and d.isoformat() not in hol]
        want = start if n == 0 else biz[n - 1].isoformat()
        assert dom.run((start, n, hol)) == want


def test_split_bill_shares_add_up():
    rng = item_rng(2, NAME, 1, 0)
    dom = mod.SplitBill(rng, 1, mod.LEVELS[1], None)
    for _ in range(100):
        total, people, tip = dom.random_args(rng)
        shares = dom.run((total, people, tip))
        tip_c = int((Decimal(total) * tip / 100).to_integral_value(ROUND_HALF_UP))
        assert sum(shares) == total + tip_c
        assert max(shares) - min(shares) <= 1
