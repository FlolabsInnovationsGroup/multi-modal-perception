"""qa.multihop: self-test, determinism, sizes, knobs, and an independent re-derivation of every answer."""
import datetime as dt
import re

import pytest

from flobench.gen import _REGISTRY, build_record, item_rng
from flobench.gen import g_qa_multihop as G
from flobench.gen.world import fmt_date
from flobench.graders import grade

SEEDS = range(20)
LEVELS = G.LEVELS
GEN = _REGISTRY["qa.multihop"]  # not discover(): it would import every other generator too


def _built(level, i, seed=2026):
    return G.build(item_rng(seed, GEN.name, level, i), level)


@pytest.fixture(scope="module")
def items():
    return {(lv, i): _built(lv, i) for lv in LEVELS for i in SEEDS}


# ---- an independent replay of the records: only effective changes, latest effective date wins

def _value(org, rel, entity, day):
    best = None
    for e in org.events:
        if e.status == "ok" and e.rel == rel and e.entity == entity and e.eff <= day:
            if best is None or e.eff > best.eff:
                best = e
    return best.value if best else org.initial[(rel, entity)]


def _resolve(org, start, steps, dates):
    x = start
    for step, slot in steps:
        day = dates[slot]
        if step in ("lead", "owner", "office", "budget"):
            x = _value(org, step, x, day)
        else:
            rel, domain = ("lead", org.teams) if step == "led_team" else ("owner", org.projects)
            hits = [e for e in domain if _value(org, rel, e, day) == x]
            assert len(hits) == 1, f"{step} on {day} is not unique: {hits}"
            x = hits[0]
    return x


def _days(a, b):
    return [a + dt.timedelta(days=i) for i in range((b - a).days + 1)]


def _aggregate(org, b):
    """Day by day, straight from the replay: no change lists, no shortcuts."""
    a, z = b.dates
    if b.agg == "leaders_count":
        return len({_value(org, "lead", b.start, d) for d in _days(a, z)})
    if b.agg == "offices_count":
        return len({_value(org, "office", b.start, d) for d in _days(a, z)})
    if b.agg == "owner_days":
        return sum(_value(org, "owner", b.start, d) == b.extra for d in _days(a, z))
    total = 0
    for x in org.projects:
        team = _value(org, "owner", x, a)
        if b.agg == "team_budget_sum":
            hit = team == b.start
        else:
            hit = _value(org, "office", _value(org, "lead", team, a), a) == b.start
        total += _value(org, "budget", x, a) if hit else 0
    return total


def _out_kind(b):
    return G.AGG_OUT[b.agg] if b.agg else G.STEP_OUT[b.steps[-1][0]]


def test_every_item_passes_its_self_test(items):
    for (lv, i), b in items.items():
        rec = build_record(GEN, b.draft, seed=2026, level=lv, index=i)
        assert rec["difficulty"] == ("easy" if lv <= 2 else "hard")


def test_deterministic():
    for lv in LEVELS:
        assert _built(lv, 3).draft == _built(lv, 3).draft
    assert _built(4, 1).draft != _built(4, 2).draft


def test_prompt_sizes(items):
    for (lv, _), b in items.items():
        n = len(b.draft.prompt)
        cap = G.LONG_CAP if b.draft.edge_kind == "long_input" else G.PROMPT_CAP
        assert n <= cap
        if lv <= 3:
            assert n < 12_000
        assert b.draft.max_tokens >= 2_000


def test_knobs_grow_with_level():
    k = G.KNOBS
    for key in ("doc_chars", "people", "teams", "projects", "events", "nicknames", "near_miss", "plant", "min_traps",
                "max_tokens"):
        vals = [k[lv][key] for lv in LEVELS]
        assert vals == sorted(vals) and vals[0] < vals[-1], key
    assert [max(k[lv]["hops"]) for lv in LEVELS] == sorted(max(k[lv]["hops"]) for lv in LEVELS)
    assert max(k[2]["hops"]) <= 2 and min(k[5]["hops"]) >= 5
    assert k[2]["agg_share"] == k[3]["agg_share"] == 0 < k[4]["agg_share"] <= k[5]["agg_share"]
    assert GEN.levels == (2, 3, 4, 5)


def test_answer_rederived_independently(items):
    for b in items.values():
        got = _aggregate(b.org, b) if b.agg else _resolve(b.org, b.start, b.steps, b.dates)
        assert got == b.gold, (b.agg, b.draft.notes)


def test_wrong_answer_is_a_real_trap(items):
    for b in items.values():
        wrong_val = b.traps[b.wrong_mode]
        assert wrong_val is not None and wrong_val != b.gold
        assert G.answer_text(_out_kind(b), wrong_val) in b.draft.wrong


def test_enough_traps_per_level(items):
    for (lv, _), b in items.items():
        distinct = {repr(v) for m, v in b.traps.items() if v is not None and v != b.gold and m != "injected"}
        need = G.KNOBS[lv]["min_traps"]
        assert len(distinct) >= (min(need, 3) if _out_kind(b) == "count" else need)


def test_grader_accepts_formats_and_rejects_hedging(items):
    for b in items.values():
        kind = _out_kind(b)
        gold = G.answer_text(kind, b.gold)
        for ok in (f"Working...\nAnswer: {gold}", f"**Answer:** {gold}", f"Final answer: {gold}.",
                   f"answer: {gold.lower()}"):
            assert grade(b.draft.grader, ok).passed, (ok, b.draft.grader)
        wrong = G.answer_text(kind, b.traps[b.wrong_mode])
        for bad in (f"Answer: {gold} or {wrong}", f"Answer: {gold}\nAnswer: {wrong}", f"Answer: {wrong}",
                    f"The answer is {gold}."):
            assert not grade(b.draft.grader, bad).passed, bad


def test_tiers_4_and_5_mix_aggregates_and_long_chains(items):
    for lv in (4, 5):
        got = [items[(lv, i)] for i in SEEDS]
        aggs = {b.agg for b in got if b.agg}
        assert len(aggs) >= 2 and sum(not b.agg for b in got) >= (4 if lv == 4 else 1)
        assert lv == 4 or sum(bool(b.agg) for b in got) >= 0.7 * len(got)
        assert all(b.agg or len(b.steps) >= (3 if lv == 4 else 5) for b in got)
        for b in got:
            if b.agg in ("team_budget_sum", "city_budget_sum"):
                assert b.draft.notes and b.gold > 0
            if b.agg in ("leaders_count", "offices_count"):
                assert b.gold >= 2


def test_count_formats():
    spec = G.grader_for("count", 3, [])
    for ok in ("Answer: 3", "Answer: three", "**Answer:** 3 people", "Answer: 3."):
        assert grade(spec, ok).passed, ok
    for bad in ("Answer: 4", "Answer: 3 or 4", "Answer: 13", "Answer: 3 (maybe 4)"):
        assert not grade(spec, bad).passed, bad


def test_money_formats():
    spec = G.grader_for("money", 1_250_000, [])
    for ok in ("Answer: $1,250,000", "Answer: 1250000", "Answer: $1.25 million", "Answer: 1,250k", "Answer: $1,250,000.00"):
        assert grade(spec, ok).passed, ok
    for bad in ("Answer: $250,000", "Answer: $1,250,000 (or $1,300,000)", "Answer: $11,250,000"):
        assert not grade(spec, bad).passed, bad


def test_changes_are_stated_in_the_documents(items):
    for b in items.values():
        for e in b.org.events:
            if e.status != "ok":
                continue
            text = b.statements[e.eid]
            assert text in b.draft.prompt
            if not e.immediate:
                assert fmt_date(e.eff) in text


def test_contradicted_fact_sits_in_the_register(items):
    for b in items.values():
        if b.draft.edge_kind != "contradictory":
            continue
        conflict = next(e for e in b.org.events if e.status == "conflict")
        text = b.statements[conflict.target]
        docs = re.split(r"--- Document \d+ ---\n", b.draft.prompt)
        holder = [d for d in docs if text in d]
        assert holder and all(d.startswith("PROGRAMME OFFICE REGISTER") for d in holder)


def test_nicknames_introduced_once(items):
    for b in items.values():
        body = b.draft.prompt.split("=== END OF DOCUMENTS ===")[0]
        for p in b.org.people:
            if p.nickname:
                intros = [s for s in re.split(r"(?<=[.)])\s", body) if p.name in s and f"'{p.nickname}'" in s]
                assert len(intros) == 1, (p, intros)
