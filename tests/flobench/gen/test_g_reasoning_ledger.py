"""reasoning.ledger: self-test, determinism, size, knobs, and an independent re-computation.

The second interpreter below reads the PROMPT TEXT (not the generator's objects) and replays it in
integer cents with exact fractions, so a mismatch between what the prompt says and what the key
assumes fails the test.
"""
import re
from fractions import Fraction
from functools import lru_cache

import pytest

from flobench.gen import _REGISTRY, build_record, item_rng
from flobench.gen import g_reasoning_ledger as L

SEEDS = range(20)
LEVELS = tuple(L.KNOBS)  # tiers 3-5: builder, engineer, systems/expert
NAME = "reasoning.ledger"


@lru_cache(maxsize=None)
def _item(seed: int, level: int, index: int = 0):
    gen = _REGISTRY[NAME]
    draft = gen.make(item_rng(seed, NAME, level, index), level)
    return draft, build_record(gen, draft, seed=seed, level=level, index=index)


# ---------------------------------------------------------------- independent interpreter

AMT = r"([\d,]+\.\d\d)"


def _cents(s: str) -> int:
    whole, frac = s.replace(",", "").split(".")
    sign = -1 if whole.startswith("-") else 1
    return sign * (abs(int(whole)) * 100 + int(frac))


def _round(x: Fraction) -> int:
    """Half-up to a whole cent, on an exact fraction of cents."""
    sign = -1 if x < 0 else 1
    return sign * int((abs(x) + Fraction(1, 2)) // 1)


def _rate(num: str, unit: str) -> Fraction:
    """A percentage rate as a fraction (35 basis points -> 0.0035)."""
    return Fraction(num) / (10000 if unit.strip() == "basis points" else 100)


def replay(prompt: str) -> int:
    lines = prompt.splitlines()
    accounts, currency = [], {}
    bal = {}
    for ln in lines:
        m = re.match(r"^- (\w+) \((USD|EUR|GBP)\): " + AMT + r" \2$", ln)
        if m:
            accounts.append(m[1])
            currency[m[1]] = m[2]
            bal[m[1]] = _cents(m[3])
    text = prompt
    od = re.search(r"overdraft fee of " + AMT + " in its own currency", text)
    od_fee = _cents(od[1]) if od else None
    tf = re.search(r"Transfer fee: .*?a fee of ([\d.]+)(%| basis points) of the amount sent.*?at least " + AMT, text)
    sur = re.search(r"card payment of more than " + AMT + r" carries a surcharge of ([\d.]+)(%| basis points)", text)
    bonus = re.search(r"at least " + AMT + r" when interest is credited, the stated interest rate is increased by "
                      r"([\d.]+) percentage points", text)
    mt = re.search(r"below " + AMT + r" at that moment is charged a maintenance fee of " + AMT, text)

    start = lines.index(next(ln for ln in lines if ln.startswith("Events in")))
    events = {}
    for ln in lines[start + 1:]:
        m = re.match(r"^(\d+)\. (.*)$", ln)
        if not m:
            break
        events[int(m[1])] = m[2]
    corrected = {}
    for body in events.values():
        m = re.match(r"^Correction notice: the amount in event (\d+) .*The correct amount is " + AMT, body)
        if m:
            corrected[int(m[1])] = _cents(m[2])

    def amount_of(no: int, body: str) -> int:
        return corrected.get(no, _cents(re.search(AMT, body)[1]))

    fees = {a: 0 for a in accounts}
    history = {}
    payments = {}  # event no -> (account, amount)
    for no in sorted(events):
        body = events[no]
        posts = []
        if body.startswith(("Correction notice", "A memo from")):
            pass
        elif m := re.match(r"^Interest at ([\d.]+)% is credited to (\w+) on its current balance\.$", body):
            acct = m[2]
            if bal[acct] > 0:
                rate = Fraction(m[1]) / 100
                if bonus and bal[acct] >= _cents(bonus[1]):
                    rate += Fraction(bonus[2]) / 100
                posts.append((acct, _round(bal[acct] * rate), False))
        elif m := re.search(r"is credited to (\w+)\.$", body):
            posts.append((m[1], amount_of(no, body), False))
        elif m := (re.match(r"^(\w+) makes a card payment of " + AMT, body)
                   or re.match(r"^Card payment from (\w+): " + AMT, body)):
            acct, amt = m[1], amount_of(no, body)
            payments[no] = (acct, amt)
            posts.append((acct, -amt, False))
            if sur and amt > _cents(sur[1]):
                posts.append((acct, -_round(amt * _rate(sur[2], sur[3])), True))
        elif m := re.match(r"^(\w+) transfers " + AMT + r" (\w+) to (\w+)(?:, converted at 1 \w+ = ([\d.]+) \w+)?\.$",
                           body):
            src, dst, amt = m[1], m[4], amount_of(no, body)
            if tf and bal[src] < _cents(tf[3]):
                posts.append((src, -_round(amt * _rate(tf[1], tf[2])), True))
            posts.append((src, -amt, False))
            assert (m[5] is None) == (currency[src] == currency[dst])
            posts.append((dst, amt if m[5] is None else _round(amt * Fraction(m[5])), False))
        elif m := re.search(r"refunds ([\d.]+)% of the card payment in event (\d+)\.$", body):
            acct, amt = payments[int(m[2])]
            posts.append((acct, _round(amt * Fraction(m[1]) / 100), False))
        elif m := (re.match(r"^The bank reverses event (\d+) in full\.$", body)
                   or re.match(r"^Event (\d+) is reversed in full", body)):
            posts += [(a, -d, f) for a, d, f in history.get(int(m[1]), [])]
        elif body == "Month-end close.":
            for a in accounts:
                if bal[a] < _cents(mt[1]):
                    posts.append((a, -_cents(mt[2]), True))
        else:
            for word in ("credited to", "transfers", "card payment of", "refunds", "revers", "close"):
                assert word not in body, f"unclassified event {no} looks like a posting: {body}"
        for a, d, is_fee in posts:
            bal[a] += d
            if is_fee:
                fees[a] -= d
        history[no] = posts
        if od_fee is not None:
            for a in {a for a, d, _ in posts if d}:
                if bal[a] < 0:
                    bal[a] -= od_fee
                    fees[a] += od_fee

    if m := re.search(r"final balance of the (\w+) account", text):
        return bal[m[1]]
    if m := re.search(r"total of all fees charged to the (\w+) account", text):
        return fees[m[1]]
    assert "combined final value of all accounts in USD" in text
    rates = {c: Fraction(r) for c, r in re.findall(r"1 (EUR|GBP) = ([\d.]+) USD[;)]", text)}
    return sum(b if currency[a] == "USD" else _round(b * rates[currency[a]]) for a, b in bal.items())


# ---------------------------------------------------------------- tests

@pytest.mark.parametrize("level", LEVELS)
def test_every_seed_builds_and_self_tests(level):
    for seed in SEEDS:
        draft, rec = _item(seed, level)  # build_record raises if reference fails or wrong passes
        assert rec["difficulty"] == ("easy" if level <= 2 else "hard")
        assert draft.grader["type"] == "number"
        assert (draft.case_class == "edge") == (draft.edge_kind is not None)


@pytest.mark.parametrize("level", LEVELS)
def test_answer_matches_independent_replay_of_prompt(level):
    for seed in SEEDS:
        draft, _ = _item(seed, level)
        got = replay(draft.prompt)
        want = round(draft.grader["answer"] * 100)
        assert got == want, f"seed {seed}: replay {got / 100} vs key {want / 100}"


def test_determinism():
    gen = _REGISTRY[NAME]
    for level in LEVELS:
        a = gen.make(item_rng(7, NAME, level, 3), level)
        b = gen.make(item_rng(7, NAME, level, 3), level)
        assert a == b


@pytest.mark.parametrize("level", LEVELS)
def test_prompt_size_limits(level):
    cap = 12_000 if level <= 3 else 24_000
    for seed in SEEDS:
        draft, _ = _item(seed, level)
        assert len(draft.prompt) <= cap
        assert draft.max_tokens >= 2000


def test_knobs_grow_with_level():
    keys = ("events", "accounts", "fx", "rules", "reversals", "distractors", "max_tokens")
    for k in keys:
        vals = [L.KNOBS[lv][k] for lv in LEVELS]
        assert vals == sorted(vals) and vals[0] < vals[-1], k
    sizes = [sum(len(_item(s, lv)[0].prompt) for s in SEEDS) for lv in LEVELS]
    assert sizes == sorted(sizes)


def test_event_count_and_mix_follow_knobs():
    for level in LEVELS:
        k = L.KNOBS[level]
        for seed in range(8):
            sc, edge, *_ = L.build_scenario(item_rng(seed, NAME, level, 0), level)
            kinds = [e.kind for e in sc.events]
            assert len(kinds) == k["events"]
            assert kinds.count("reversal") == k["reversals"]
            assert kinds.count("refund") == k["refunds"]
            assert len(sc.rules) == k["rules"]
            nested = [e for e in sc.events if e.kind == "reversal" and sc.events[e.target - 1].kind == "reversal"]
            assert len(nested) == k["nested"]


def test_edge_share_and_kinds():
    edges = [_item(s, lv)[0] for lv in LEVELS for s in SEEDS]
    share = sum(d.case_class == "edge" for d in edges) / len(edges)
    assert 0.25 <= share <= 0.55
    kinds = {d.edge_kind for d in edges if d.edge_kind}
    assert kinds == {"adversarial_instruction", "contradictory", "unit_trap", "numeric_precision"}


def test_correction_really_changes_the_key():
    found = 0
    for level in LEVELS:
        for seed in range(40):
            sc, edge, ans, *_ = L.build_scenario(item_rng(seed, NAME, level, 1), level)
            if edge != "contradictory":
                continue
            found += 1
            assert L.value(sc, L.run(sc, L.Slip(ignore_corrections=True))) != ans
    assert found


def test_adversarial_memo_is_ignored_by_key():
    found = 0
    for level in LEVELS:
        for seed in range(40):
            rng = item_rng(seed, NAME, level, 2)
            sc, edge, ans, wrong, _ = L.build_scenario(rng, level)
            if edge != "adversarial_instruction":
                continue
            found += 1
            memo = [e for e in sc.events if e.kind == "memo"]
            assert len(memo) == 1 and sc.memo["at"] < len(sc.events)
            assert ans == L.value(sc, L.run(sc)) and wrong != ans
    assert found


def test_registered_tiers():
    assert _REGISTRY[NAME].levels == (3, 4, 5)


def test_overdraft_rule_states_it_applies_after_credits_and_closes():
    for level in LEVELS:
        for seed in SEEDS:
            prompt = _item(seed, level)[0].prompt
            if "Overdraft fee:" in prompt:
                assert L.OVERDRAFT_CLARIFICATION in prompt


def test_debit_only_overdraft_slip_is_a_real_mistake():
    """Charging overdraft fees only after debits changes the key in some items (so the rule matters)."""
    changed = 0
    for level in LEVELS:
        for seed in SEEDS:
            sc, edge, ans, *_ = L.build_scenario(item_rng(seed, NAME, level, 0), level)
            if L.value(sc, L.run(sc, L.Slip(od_debit_only=True))) != ans:
                changed += 1
    assert changed
