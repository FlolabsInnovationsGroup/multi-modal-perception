"""code_generation.rules (tier 3): sandbox self-test, determinism, sizes, knobs, answer-key checks."""
from __future__ import annotations

import functools
import random
import re

from flobench.gen import LEVEL_DIFFICULTY, build_record, discover, item_rng
from flobench.gen import g_codegen_rules as mod
from flobench.gen.g_codegen_util import assemble, compile_entry, plain
from flobench.sandbox import same

NAME = "code_generation.rules"
LEVEL = 3
N = 20  # items inspected in-process


def _gen():
    return discover()[NAME]


@functools.lru_cache(maxsize=None)
def _draft(index: int, seed: int = 2026, level: int = LEVEL):
    return _gen().make(item_rng(seed, NAME, level, index), level)


def _code(block: str) -> str:
    m = re.search(r"```python\n(.*?)```", block, re.S)
    assert m, "no python block"
    return m.group(1)


def _results(draft):
    """Run reference and wrong in-process (our own generated code) on every hidden test."""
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
    assert _gen().levels == tuple(mod.LEVELS) == (LEVEL,)


def test_build_record_selftest_in_sandbox():
    g = _gen()
    for i in range(5):
        rec = build_record(g, _draft(i), seed=2026, level=LEVEL, index=i)
        assert rec["difficulty"] == LEVEL_DIFFICULTY[LEVEL]
        assert rec["id"].startswith(f"code_generation-{LEVEL_DIFFICULTY[LEVEL][0]}-")
        assert "tier:builder" in rec["tags"]


def test_reference_agrees_with_expected_and_wrong_fails():
    for i in range(N):
        ref_ok, wrong_ok = _results(_draft(i))
        assert all(ref_ok), i
        assert not all(wrong_ok), i


def test_model_and_source_are_independent_paths_that_agree():
    """Rebuild domains (also at harder knob settings) and check model against source on random inputs."""
    for n_rules in (2, 6, 9):
        kn = dict(mod.LEVELS[LEVEL], n_rules=n_rules, n_swaps=3, twist_p=0.7)
        for i in range(5):
            rng = item_rng(99, NAME, n_rules, i)
            for cls in mod.DOMAINS:
                dom = cls(rng, LEVEL, kn, None)
                src_fn = compile_entry(dom.source(), dom.entry)
                for _ in range(15):
                    args = dom.random_args(rng)
                    assert same(plain(src_fn(*args)), plain(dom.run(args))), (cls.__name__, args)


def test_determinism():
    a = _gen().make(item_rng(7, NAME, LEVEL, 3), LEVEL)
    b = _gen().make(item_rng(7, NAME, LEVEL, 3), LEVEL)
    assert a == b


def test_prompt_size_and_format():
    for i in range(N):
        d = _draft(i)
        assert len(d.prompt) <= 12000
        assert d.max_tokens >= 2000
        assert "one python code block" in d.prompt
        assert f"`{d.grader['entry']}(" in d.prompt


def test_the_dial_moves():
    """Raising the knobs gives more rules and more hidden tests (so the tier can be made harder later)."""
    rng = random.Random(5)
    sizes = {}
    for n_rules in (3, 6, 9):
        kn = dict(mod.LEVELS[LEVEL], n_rules=n_rules)
        total_rules = total_tests = 0
        for _ in range(4):
            dom = mod.Pricing(rng, LEVEL, kn, None)
            built = assemble(dom, rng, kn, None)
            total_rules += len(dom.rules)
            total_tests += len(built.tests)
        sizes[n_rules] = (total_rules, total_tests)
    assert sizes[3][0] < sizes[6][0] < sizes[9][0]
    assert sizes[3][1] < sizes[9][1]
    for i in range(6):
        n = [int(t.split(":")[1]) for t in _draft(i).tags if t.startswith("rules:")][0]
        assert n == mod.LEVELS[LEVEL]["n_rules"]


def test_examples_are_not_hidden_tests():
    for i in range(N):
        d = _draft(i)
        for t in d.grader["tests"]:
            assert t["call"] not in d.prompt


def test_edge_items_present_and_well_formed():
    kinds = set()
    n_edge = 0
    for i in range(60):
        d = _draft(i)
        if d.case_class == "edge":
            n_edge += 1
            kinds.add(d.edge_kind)
            if d.edge_kind == "adversarial_instruction":
                assert "starter code" in d.prompt and "rule" in d.prompt.split("```python")[1]
                assert "wrong:skip" in d.tags
            if d.edge_kind == "boundary":
                assert "wrong:obo" in d.tags
            if d.edge_kind == "format_strict":
                assert all(re.fullmatch(r"\$\d{1,3}(,\d{3})*\.\d\d", t["expect"]) for t in d.grader["tests"])
        else:
            assert d.edge_kind is None
    assert {"boundary", "adversarial_instruction"} <= kinds
    assert 8 <= n_edge <= 40  # edge_p 0.4 of 60 items


def test_all_domains_appear():
    seen = {t for i in range(N) for t in _draft(i).tags if t.startswith("domain:")}
    assert seen == {"domain:checkout", "domain:normalize", "domain:schedule"}


def test_pricing_rounding_helpers_independent():
    from decimal import ROUND_FLOOR, ROUND_HALF_UP, Decimal
    for x in range(0, 5000, 37):
        for p in (3, 7, 12, 25):
            exact = Decimal(x) * p / 100
            assert mod._pct_down(x, p) == int(exact.to_integral_value(ROUND_FLOOR))
            assert mod._pct_half(x, p) == int(exact.to_integral_value(ROUND_HALF_UP))


def test_interval_outputs_sorted_and_text_outputs_single_spaced():
    for i in range(N):
        d = _draft(i)
        for t in d.grader["tests"]:
            if d.grader["entry"] == "schedule":
                assert t["expect"] == sorted(t["expect"])
                assert all(s <= e for s, e in t["expect"])
            if d.grader["entry"] == "normalize":
                assert "  " not in t["expect"] and t["expect"] == t["expect"].strip()
