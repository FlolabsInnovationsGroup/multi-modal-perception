"""code_generation.stateful (tier 4): sandbox self-test, determinism, sizes, knobs, answer-key checks."""
from __future__ import annotations

import functools
import re
from collections import deque

from flobench.gen import LEVEL_DIFFICULTY, build_record, discover, item_rng
from flobench.gen import g_codegen_stateful as mod
from flobench.gen.g_codegen_util import compile_entry, plain
from flobench.sandbox import same

NAME = "code_generation.stateful"
LEVEL = 4
N = 20


def _gen():
    return discover()[NAME]


@functools.lru_cache(maxsize=None)
def _draft(index: int, seed: int = 2026):
    return _gen().make(item_rng(seed, NAME, LEVEL, index), LEVEL)


def _code(block: str) -> str:
    m = re.search(r"```python\n(.*?)```", block, re.S)
    assert m, "no python block"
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
    assert _gen().levels == tuple(mod.LEVELS) == (LEVEL,)


def test_build_record_selftest_in_sandbox():
    g = _gen()
    for i in range(5):
        rec = build_record(g, _draft(i), seed=2026, level=LEVEL, index=i)
        assert rec["id"].startswith(f"code_generation-{LEVEL_DIFFICULTY[LEVEL][0]}-")
        assert "tier:engineer" in rec["tags"]


def test_reference_agrees_with_expected_and_wrong_fails():
    for i in range(N):
        ref_ok, wrong_ok = _results(_draft(i))
        assert all(ref_ok), i
        assert not all(wrong_ok), i


def test_model_and_source_agree_on_random_sequences():
    for n_rules in (2, 4, 6):
        kn = dict(mod.LEVELS[LEVEL], n_rules=n_rules)
        for i in range(5):
            rng = item_rng(99, NAME, n_rules, i)
            for cls in mod.DOMAINS:
                dom = cls(rng, LEVEL, kn, None)
                fn = compile_entry(dom.source(), dom.entry)
                for _ in range(15):
                    args = dom.random_args(rng)
                    assert same(plain(fn(*args)), plain(dom.run(args))), (cls.__name__, args)


def _plain_lru(capacity, events):
    """Third, independent implementation for caches with only the LRU rule: a deque of keys."""
    order: deque = deque()
    vals: dict = {}
    out = []
    for ev in events:
        op, _t, key = ev[0], ev[1], ev[2]
        if op == "put":
            ev_key = None
            if key in vals:
                order.remove(key)
            elif len(vals) >= capacity:
                ev_key = order.popleft()
                del vals[ev_key]
            vals[key] = ev[3]
            order.append(key)
            out.append(ev_key)
        else:
            if key in vals:
                order.remove(key)
                order.append(key)
                out.append(vals[key])
            else:
                out.append(None)
    return out


def test_plain_lru_matches_model():
    rng = item_rng(5, NAME, 1, 0)
    hits = 0
    for _ in range(60):
        dom = mod.Cache(rng, LEVEL, dict(mod.LEVELS[LEVEL], n_rules=1), None)
        assert len(dom.rules) == 1
        for _ in range(5):
            args = dom.random_args(rng)
            assert dom.run(args) == _plain_lru(*args)
            hits += any(x is not None for x in _plain_lru(*args))
    assert hits > 50


def test_determinism():
    a = _gen().make(item_rng(7, NAME, LEVEL, 2), LEVEL)
    b = _gen().make(item_rng(7, NAME, LEVEL, 2), LEVEL)
    assert a == b


def test_prompt_size_and_tokens():
    for i in range(N):
        d = _draft(i)
        assert len(d.prompt) <= 24000
        assert d.max_tokens >= 4000
        assert "one python code block" in d.prompt


def test_knob_table_drives_items():
    for i in range(8):
        n = [int(t.split(":")[1]) for t in _draft(i).tags if t.startswith("rules:")][0]
        assert 6 <= n <= mod.LEVELS[LEVEL]["n_rules"]  # rate limiter: all 6 rules (+ twists); cache: 7
    lo, hi = mod.LEVELS[LEVEL]["n_events"]
    rng = item_rng(3, NAME, LEVEL, 0)
    dom = mod.RateLimiter(rng, LEVEL, mod.LEVELS[LEVEL], None)
    assert all(lo <= len(dom.random_args(rng)[0]) <= hi for _ in range(20))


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
                assert "wrong:skip" in d.tags and "starter code" in d.prompt
            if d.edge_kind == "ambiguous":
                assert "wrong:tiebreak" in d.tags
    assert {"boundary", "adversarial_instruction"} <= kinds
    assert 14 <= n_edge <= 40


def test_both_domains_appear():
    seen = {t for i in range(N) for t in _draft(i).tags if t.startswith("domain:")}
    assert seen == {"domain:rate_limit", "domain:cache_run"}


def test_outputs_have_one_answer_per_event():
    for i in range(N):
        d = _draft(i)
        for t in d.grader["tests"]:
            assert len(t["expect"]) == t["call"].count("['")
