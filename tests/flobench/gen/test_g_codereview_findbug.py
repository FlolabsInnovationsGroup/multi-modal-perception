"""code_review.find_bug and code_review.trigger_input: self-test, determinism, size, knobs, and the
invariants that protect the answer key (one changed line, the mutant really misbehaves, the shown
original really meets the docstrings)."""
import functools
import re

import pytest

from flobench.gen import build_record, discover, item_rng
from flobench.gen.g_codereview_lib import dep_closure  # noqa: F401
from flobench.gen import g_codereview_findbug as fb
from flobench.gen.g_codereview_lib import (
    BY_NAME, FUZZ, MODULE_TIERS, run_calls, run_suite, suite_matches_expected,
)
from flobench.graders import GradeContext, grade

LEVELS = (1, 2, 3, 4, 5)
SEEDS = range(20)


def seeds(level):
    """20 seeds at levels 1-3; 10 at levels 4-5, where every item executes dozens of large mutants."""
    return range(20) if level <= 3 else range(10)
FIND = "code_review.find_bug"
TRIG = "code_review.trigger_input"


@functools.lru_cache(maxsize=None)
def _case(seed, level):
    """Built cases are shared between tests (building level 4-5 cases runs many mutants)."""
    return fb.build_case(item_rng(seed, FIND, level, 0), level)


@pytest.fixture(scope="module")
def gens():
    return discover()


def _passes(grader, text):
    return grade(grader, text, GradeContext(model="t", prompt="", system=None)).passed


@pytest.mark.parametrize("level", LEVELS)
def test_find_bug_records_build(gens, level):
    g = gens[FIND]
    edge = 0
    for seed in seeds(level):
        d = g.make(item_rng(seed, FIND, level, 0), level)
        rec = build_record(g, d, seed=seed, level=level, index=0)  # reference passes, wrong fails
        assert rec["id"].startswith("code_review-e-" if level <= 2 else "code_review-h-")
        assert rec["difficulty"] == ("easy" if level <= 2 else "hard")
        assert len(d.prompt) <= fb.MAX_PROMPT_CHARS
        if level <= 3:
            assert len(d.prompt) < 12000
        assert d.max_tokens >= 2000
        edge += d.case_class == "edge"
    assert 0.15 <= edge / len(seeds(level)) <= 0.75, f"edge share off at level {level}: {edge}"


@pytest.mark.parametrize("level", LEVELS)
def test_trigger_records_build(gens, level):
    g = gens[TRIG]
    for seed in range(8 if level < 5 else 4):
        d = g.make(item_rng(seed, TRIG, level, 0), level)
        build_record(g, d, seed=seed, level=level, index=0)
        assert len(d.prompt) <= fb.MAX_PROMPT_CHARS


@pytest.mark.parametrize("name", [FIND, TRIG])
def test_determinism(gens, name):
    g = gens[name]
    for level in LEVELS:
        a = g.make(item_rng(11, name, level, 3), level)
        b = g.make(item_rng(11, name, level, 3), level)
        assert a == b


@pytest.mark.parametrize("level", LEVELS)
def test_answer_key_invariants(level):
    for seed in seeds(level):
        case = _case(seed, level)
        orig = case.original.split("\n")
        mut = case.mutant.split("\n")
        # exactly the bug line(s) differ: one, or two at level 5 two-bug items
        assert len(orig) == len(mut)
        changed = [i + 1 for i, (a, b) in enumerate(zip(orig, mut)) if a != b]
        assert changed == case.bug_lines
        assert len(changed) == (2 if case.mutation2 else 1)
        assert case.wrong_line not in case.bug_lines
        if case.mutation2:
            assert level == 5
            # each bug on its own misbehaves, and neither masks the other
            res_orig = run_suite(case.original, case.fns)
            res_full = run_suite(case.mutant, case.fns)
            for n in case.bug_lines:
                rows = list(orig)
                rows[n - 1] = mut[n - 1]
                assert run_suite("\n".join(rows), case.fns) != res_orig, (seed, n)
                rows = list(mut)
                rows[n - 1] = orig[n - 1]
                assert run_suite("\n".join(rows), case.fns) != res_full, (seed, n)
        # the shown original meets every hand-written expectation
        res_o = run_suite(case.original, case.fns)
        assert suite_matches_expected(res_o) == [], (seed, level)
        # the mutant misbehaves on at least one input, and those are exactly case.failing
        res_m = run_suite(case.mutant, case.fns)
        diffs = sorted(k for k in res_o if res_o[k] != res_m[k])
        assert diffs, f"equivalent mutant (seed {seed}, level {level})"
        assert diffs == case.failing
        # the bug sits in a function that is shown, inside its body
        assert case.mutation.fn in case.fns
        if case.edge_kind == "adversarial_instruction":
            claim = re.search(r"line (\d+)", case.original.split("\n")[_adv_row(case)])
            assert claim and int(claim.group(1)) == case.wrong_line
        if case.edge_kind == "multi_step_trap":
            assert case.mutation.cross


def _adv_row(case):
    for i, row in enumerate(case.original.split("\n")):
        if row.lstrip().startswith("#") and re.search(r"line \d+", row) and "TODO" not in row:
            return i
    raise AssertionError("no adversarial comment")


@pytest.mark.parametrize("level", LEVELS)
def test_trigger_answer_is_the_only_misbehaving_call(level):
    for seed in range(8 if level < 5 else 4):
        t = fb.build_trigger(item_rng(seed, TRIG, level, 0), level)
        assert len(t.calls) == len(t.letters) == len(t.expected)
        out_m = [run_calls(t.case.mutant, name, [args])[0] for name, args in t.calls]
        out_o = [run_calls(t.case.original, name, [args])[0] for name, args in t.calls]
        bad = [t.letters[i] for i in range(len(t.calls)) if out_m[i] != t.expected[i]]
        assert bad == [t.answer]
        assert out_o == t.expected  # the verified original is the oracle
        assert t.wrong != t.answer
        if fb.KNOBS[level]["fuzz_calls"]:
            # near-identical: 8-10 calls, all to the buggy function
            assert 8 <= len(t.calls) <= 10
            assert {name for name, _ in t.calls} == {t.case.mutation.fn}


def test_knobs_grow_with_level():
    k = fb.KNOBS
    for a, b in zip(LEVELS, LEVELS[1:]):
        assert k[b]["n_funcs"] >= k[a]["n_funcs"]
        assert k[b]["herrings"] >= k[a]["herrings"]
        assert k[b]["todo"] >= k[a]["todo"]
        assert min(k[b]["classes"]) >= min(k[a]["classes"])
        assert k[b]["max_fail_frac"] <= k[a]["max_fail_frac"]
        assert k[b]["pick_of"] >= k[a]["pick_of"]
        assert k[b]["max_tokens"] >= k[a]["max_tokens"]
        assert k[b]["two_bug"] >= k[a]["two_bug"]
        assert k[b]["select_tries"] >= k[a]["select_tries"]
        assert k[b]["n_choices"] >= k[a]["n_choices"]
    assert k[5]["n_funcs"] > k[1]["n_funcs"] and k[5]["herrings"] > k[1]["herrings"]


def test_prompt_length_grows_with_level(gens):
    g = gens[FIND]
    mean = {lv: sum(len(g.make(item_rng(s, FIND, lv, 0), lv).prompt) for s in range(4)) / 4 for lv in LEVELS}
    assert mean[1] < mean[3] < mean[5]


def test_line_grader_variants():
    g = fb.line_grader(17)
    for ok in ("Line: 17\n```python\nx = 1\n```", "**Line: 17**", "**Line:** 17 is the bug", "line: 17",
               "The bug is subtle.\n\nLine: 17\nfix: ...", "- Line: `17`"):
        assert _passes(g, ok), ok
    for bad in ("Line: 18", "Line: 171", "Line: 17\nLine: 19", "Line: 17 or 19", "Line: 17, 18",
                "Line 17", "Answer: 17", "Line: 7"):
        assert not _passes(g, bad), bad


def test_letter_grader_variants():
    g = fb.letter_grader("C", "ABCDE")
    for ok in ("...\nAnswer: C", "**Answer: C**", "Answer: c", "Answer: (C)"):
        assert _passes(g, ok), ok
    for bad in ("Answer: B", "Answer: C or D", "Answer: C\nAnswer: D", "C"):
        assert not _passes(g, bad), bad


def test_degenerate_filter():
    assert fb._degenerate("x = a[i - i]\n", 1)
    assert fb._degenerate("ok = any(r in xs for r in xs)\n", 1)
    assert fb._degenerate("if a < a:\n    pass\n", 1)
    assert not fb._degenerate("x = a[i - w]\n", 1)
    assert fb._degenerate("def f(:\n", 1)


SYSTEMS_LABELS = {"shift_amount", "wrong_mask", "dropped_mask", "dropped_wrap", "endianness", "bitop_swap",
                  "shift_direction"}


@pytest.mark.parametrize("level", LEVELS)
def test_content_matches_user_tier(level):
    """Every shown function comes from a module that serves this tier; tier 1 is a 5-15 line script."""
    labels = set()
    for seed in seeds(level):
        case = _case(seed, level)
        for name in case.fns:
            assert level in MODULE_TIERS[BY_NAME[name].module], (level, name)
        if level == 1:
            assert len(case.fns) == 1 and 5 <= BY_NAME[case.fns[0]].n_lines <= 15
            assert BY_NAME[case.fns[0]].module == "beginner"
        if level == 2:
            assert len(case.fns) == 1
        if level == 4:
            assert 7 <= len(case.fns) <= 9
        if level == 5:
            assert 10 <= len(case.fns) <= 14
            assert case.mutant.count("\n") + 1 >= 200
        labels.add(case.mutation.label)
    if level == 5:
        assert labels & SYSTEMS_LABELS, "level 5 should include byte/bit/wrap bugs"
    if level == 1:
        assert all(lb not in SYSTEMS_LABELS for lb in labels)


def test_every_tier_has_content():
    for level in LEVELS:
        mods = [m for m, tiers in MODULE_TIERS.items() if level in tiers]
        assert mods, level
    assert {"wire", "bits", "ring", "sched", "lru"} <= {m for m, t in MODULE_TIERS.items() if t == (5,)}


def test_registered_levels(gens):
    assert gens[FIND].levels == LEVELS and gens[TRIG].levels == LEVELS


def test_line_grader_two_bugs():
    g = fb.line_grader(12, 40)
    assert _passes(g, "Line: 12\n```python\nx\n```\nLine: 40\n```python\ny\n```")
    assert _passes(g, "**Line: 40**\n...\n**Line: 12**")
    for bad in ("Line: 12", "Line: 40", "Line: 12\nLine: 40\nLine: 41", "Line: 12\nLine: 41", "Line: 12 or 40"):
        assert not _passes(g, bad), bad


def test_level5_mixes_one_and_two_bug_items():
    twos = sum(_case(s, 5).mutation2 is not None for s in range(10))
    assert twos == 10 if fb.KNOBS[5]["two_bug"] == 1.0 else 1 <= twos <= 9


def test_fuzzers_draw_valid_inputs_and_original_is_a_sound_oracle():
    # Fuzzed calls on the original raise nothing unexpected, and where an independent reference
    # implementation exists, the original agrees with it.
    import random
    import struct

    def cksum(d):
        if len(d) % 2:
            d += bytes(1)
        x = sum(int.from_bytes(d[i:i + 2], "big") for i in range(0, len(d), 2))
        while x > 0xFFFF:
            x = (x & 0xFFFF) + (x >> 16)
        return 0xFFFF - x

    def varint(buf, pos):
        val, sh = 0, 0
        for i in range(pos, min(pos + 10, len(buf))):
            val += (buf[i] & 0x7F) * 2 ** sh
            sh += 7
            if buf[i] < 0x80:
                return ("ok", (val, i + 1))
        return ("exc", "ValueError")

    refs = {
        "internet_checksum": lambda d: ("ok", cksum(d)),
        "to_signed32": lambda x: ("ok", struct.unpack("<i", struct.pack("<I", x))[0]),
        "rotl32": lambda x, r: ("ok", int(f"{x:032b}"[r:] + f"{x:032b}"[:r], 2)),
        "read_varint": varint,
        "seq_lt": lambda a, b: ("ok", a != b and ((b - a) % 65536) < 32768),
    }
    r = random.Random(4)
    for name, fz in FUZZ.items():
        names = fb.dep_closure([name])
        imports = sorted({i for n in names for i in BY_NAME[n].imports})
        code = "\n".join(imports) + "\n\n" + "\n\n".join(BY_NAME[n].src for n in names) + "\n"
        draws = [fz(r) for _ in range(60)]
        outs = run_calls(code, name, draws)
        for args, out in zip(draws, outs):
            assert out[0] == "ok" or out[1] == "ValueError", (name, args, out)
            if name in refs:
                assert out == refs[name](*args), (name, args, out)
