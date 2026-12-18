"""code_generation.machines (tiers 4-5): sandbox self-test, determinism, sizes, knobs, independent checks."""
from __future__ import annotations

import functools
import re

import pytest

from flobench.gen import LEVEL_DIFFICULTY, build_record, discover, item_rng
from flobench.gen import g_codegen_machines as mod
from flobench.gen.g_codegen_util import compile_entry, plain
from flobench.sandbox import same

NAME = "code_generation.machines"
LEVELS = (4, 5)
N = 15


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
        assert rec["id"].startswith(f"code_generation-{LEVEL_DIFFICULTY[level][0]}-")


@pytest.mark.parametrize("level", LEVELS)
def test_reference_agrees_with_expected_and_wrong_fails(level):
    for i in range(N):
        ref_ok, wrong_ok = _results(_draft(level, i))
        assert all(ref_ok), (level, i)
        assert not all(wrong_ok), (level, i)


@pytest.mark.parametrize("level", LEVELS)
def test_model_and_source_agree(level):
    """Dual reference: the model and the separately written solution agree, including every optional rule group."""
    for i in range(8):
        rng = item_rng(99, NAME, level, i)
        for cls in mod.DOMAINS:
            kn = dict(mod.LEVELS[level])
            if i % 2:  # every optional group on
                kn.update(vm_opt=len(mod.VM_OPT), tcp_opt=len(mod.TCP_OPT), mvcc_opt=len(mod.MVCC_OPT))
            dom = cls(rng, level, kn, None)
            fn = compile_entry(dom.source(), dom.entry)
            for args in dom.boundary_args(rng, 2) + [dom.random_args(rng) for _ in range(25)]:
                assert same(plain(fn(*args)), plain(dom.run(args))), (cls.__name__, args)


def test_determinism():
    for level in LEVELS:
        assert _gen().make(item_rng(7, NAME, level, 4), level) == _gen().make(item_rng(7, NAME, level, 4), level)


def test_prompt_size_and_tokens():
    for level in LEVELS:
        for i in range(N):
            d = _draft(level, i)
            assert len(d.prompt) <= 24000
            assert d.max_tokens >= 8000
            assert "one python code block" in d.prompt
            for t in d.grader["tests"]:
                assert t["call"] not in d.prompt


def test_rule_counts_by_tier():
    """About 8-10 interacting rules at tier 4 and 12-15 at tier 5."""
    for level, (lo, hi) in ((4, (8, 10)), (5, (11, 15))):
        for i in range(N):
            n = [int(t.split(":")[1]) for t in _draft(level, i).tags if t.startswith("rules:")][0]
            assert lo <= n <= hi, (level, i, n)


def test_all_domains_at_both_tiers():
    for level in LEVELS:
        seen = {t for i in range(N) for t in _draft(level, i).tags if t.startswith("domain:")}
        assert seen == {"domain:run_vm", "domain:tcp_receive", "domain:mvcc"}


# ---- independent checks of the reference models

def _vm(opt, w=8, limit=50):
    rng = item_rng(1, NAME, 5, 0)
    vm = mod.VM(rng, 5, mod.LEVELS[5], None)
    vm.opt, vm.w, vm.limit, vm.s, vm.r, vm.m = set(opt), w, limit, 4, 2, 2
    return vm


def test_vm_c_division_and_wrap():
    vm = _vm({"divmod"})
    for a, b, q, r in ((-7, 2, -3, -1), (7, -2, -3, 1), (-7, -2, 3, -1), (7, 2, 3, 1)):
        res = vm.run(([["PUSH", a], ["PUSH", b], ["DIV"], ["PUSH", a], ["PUSH", b], ["MOD"]], []))
        assert res["stack"] == [q, r]
    res = vm.run(([["PUSH", -128], ["PUSH", -1], ["DIV"]], []))
    assert res["stack"] == [-128] and res["status"] == "end"
    assert vm.run(([["PUSH", 127], ["PUSH", 1], ["ADD"], ["PUSH", 200]], []))["stack"] == [-128, -56]


def test_vm_errors_are_atomic_and_not_counted():
    vm = _vm({"divmod", "stack_limit"})
    res = vm.run(([["PUSH", 5], ["PUSH", 0], ["DIV"]], []))
    assert res == {"status": "div_zero", "pc": 2, "steps": 2, "stack": [5, 0], "out": []}
    res = vm.run(([["PUSH", 1]] * 5, []))
    assert res["status"] == "overflow" and res["steps"] == 4 and res["pc"] == 4
    res = vm.run(([["PUSH", 0], ["JZ", 9]], []))
    assert res["status"] == "bad_jump" and res["stack"] == [0]
    res = vm.run(([["PUSH", 1], ["JZ", 9]], []))
    assert res["status"] == "end" and res["stack"] == []


def test_vm_shifts_and_timeout():
    vm = _vm({"shifts"}, w=8, limit=2)
    res = vm.run(([["PUSH", -8], ["PUSH", 1], ["SHR"]], []))
    assert res["status"] == "timeout" and res["steps"] == 2 and res["pc"] == 2 and res["stack"] == [-8, 1]
    vm.limit = 10
    assert vm.run(([["PUSH", -8], ["PUSH", 1], ["SHR"]], []))["stack"] == [124]
    assert vm.run(([["PUSH", -8], ["PUSH", 9], ["SAR"]], []))["stack"] == [-4]
    assert vm.run(([["PUSH", 1], ["PUSH", 7], ["SHL"]], []))["stack"] == [-128]


def test_tcp_wraparound_and_out_of_order():
    rng = item_rng(2, NAME, 4, 0)
    tcp = mod.TCP(rng, 4, mod.LEVELS[4], None)
    tcp.opt, tcp.win, tcp.bits = set(), 10, 16
    isn = 65534
    res = tcp.run((isn, [["seg", 0, "cd"], ["seg", 65534, "ab"], ["seg", 65535, "bc"], ["seg", 12, "z"]]))
    assert res["data"] == "abcd"
    assert res["acks"] == [65534, 2, 2, 2]
    assert res["dup_bytes"] == 2 and res["dropped"] == 1


def test_mvcc_first_committer_wins_and_read_own_writes():
    rng = item_rng(3, NAME, 4, 0)
    db = mod.MVCC(rng, 4, mod.LEVELS[4], None)
    db.opt = set()
    ops = [["begin", "A"], ["begin", "B"], ["write", "A", "k", 1], ["read", "A", "k"], ["read", "B", "k"],
           ["write", "B", "k", 2], ["commit", "A"], ["commit", "B"], ["begin", "C"], ["read", "C", "k"],
           ["commit", "C"], ["commit", "C"]]
    assert db.run((ops,)) == [0, 0, "ok", 1, None, "ok", 1, "conflict", 1, 1, 2, "error"]
