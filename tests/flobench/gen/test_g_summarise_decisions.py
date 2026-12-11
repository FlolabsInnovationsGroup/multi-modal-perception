"""summarise.decisions: self-test, determinism, sizes, knobs, and natural summaries that must pass or fail."""
import pytest

from flobench.gen import _REGISTRY, build_record, item_rng
from flobench.gen import g_summarise_decisions as G
from flobench.gen.world import MONTHS, ordinal
from flobench.graders import count_words, grade

SEEDS = range(20)
LEVELS = G.LEVELS
GEN = _REGISTRY["summarise.decisions"]  # not discover(): it would import every other generator too


def _built(level, i, seed=2026):
    return G.build(item_rng(seed, GEN.name, level, i), level)


@pytest.fixture(scope="module")
def items():
    return {(lv, i): _built(lv, i) for lv in LEVELS for i in SEEDS}


# ---- hand-built natural summaries, in several phrasings

def _casual_fig(d):
    if d.kind == "money":
        return f"${d.fig / 1000:g}k"
    if d.kind == "units":
        return f"{d.fig:,} {d.unit}"
    return f"{d.fig} percent"


def _plain_fig(d):
    if d.kind == "money":
        return f"{d.fig:,} dollars"
    if d.kind == "units":
        return f"{d.fig} {d.unit}"
    return f"{d.fig} per cent"


def phrasings(b):
    ds = b.decisions
    month = lambda d: MONTHS[d.due.month - 1]  # noqa: E731
    return {
        "prose": " ".join(f"{d.owner.first} will deliver the {d.topic} at {_casual_fig(d)} by {month(d)} {d.due.day}."
                          for d in ds),
        "bullets_iso": "\n".join(f"- {d.topic}: {d.owner.last}, {d.fig_text}, due {d.due.isoformat()}" for d in ds),
        "owns": " ".join(f"{d.owner.name} owns the {d.topic} ({_plain_fig(d)}), due {ordinal(d.due.day)} of {month(d)}."
                         for d in ds),
        "markdown": "\n".join(f"* **{d.topic.capitalize()}**: {d.fig_text}; {d.owner.name}; {d.due.day} {month(d)[:3]}"
                              for d in ds),
    }


def test_every_item_passes_its_self_test(items):
    for (lv, i), b in items.items():
        rec = build_record(GEN, b.draft, seed=2026, level=lv, index=i)
        assert rec["difficulty"] == ("easy" if lv <= 2 else "hard")
    assert GEN.levels == (2, 3, 4, 5)


def test_deterministic():
    for lv in LEVELS:
        assert _built(lv, 4).draft == _built(lv, 4).draft
    assert _built(3, 1).draft != _built(3, 2).draft


def test_prompt_sizes(items):
    for (lv, _), b in items.items():
        n = len(b.draft.prompt)
        assert n <= (G.LONG_CAP if b.draft.edge_kind == "long_input" else G.PROMPT_CAP)
        if lv <= 3:
            assert n < 12_000
        assert b.draft.max_tokens >= 2_000


def test_knobs_grow_with_level():
    k = G.KNOBS
    for key in ("revised", "date_rev", "owner_rev", "alts", "counter", "parked", "relative", "late", "chatter",
                "background", "max_tokens"):
        vals = [k[lv][key] for lv in LEVELS]
        assert vals == sorted(vals) and vals[0] < vals[-1], key
    decs = [k[lv]["decisions"][1] for lv in LEVELS]
    assert decs == sorted(decs) and decs[0] == 3 and k[4]["decisions"][0] >= 9 and decs[-1] >= 12
    per = [k[lv]["words"][1] for lv in LEVELS]  # tighter limit per decision as the level rises
    assert per == sorted(per, reverse=True)
    recap = [k[lv]["recap"] for lv in LEVELS]
    assert recap == sorted(recap, reverse=True)


def test_superseded_figures_differ_from_finals(items):
    for b in items.values():
        finals = [d.fig for d in b.decisions]
        assert len(set(finals)) == len(finals)
        assert len({d.due for d in b.decisions}) == len(b.decisions)
        assert any(d.superseded for d in b.decisions)
        for d in b.decisions:
            for v in d.rejected:
                assert v != d.fig and v not in finals
            for v in d.superseded:  # a reopened item may go back to an earlier figure: then it is not forbidden
                assert v == d.fig or v not in finals
            assert d.due not in d.sup_dates
        none = [G._lf(s) for s in b.draft.grader["graders"][1]["none"]]
        for d in b.decisions:
            for v in G.fig_variants(d.kind, d.fig):
                assert not any(f in G._lf(v) for f in none), (v, none)


def test_natural_summaries_pass(items):
    for b in items.values():
        for name, text in phrasings(b).items():
            if count_words(text) > b.limit:
                # only the wordiest phrasing may overrun the tight tier-5 limit
                assert name == "owns" and b.limit == G.KNOBS[5]["words"][0] + G.KNOBS[5]["words"][1] * len(b.decisions)
                continue
            v = grade(b.draft.grader, text)
            assert v.passed, (name, v.reason, text)


def test_negated_mentions_still_pass(items):
    for b in items.values():
        d = next(x for x in b.decisions if x.superseded)
        old = G.fig_text(d.kind, d.superseded[-1], d.unit)
        text = G.reference_summary(b.decisions).replace(f": {d.fig_text},", f": {d.fig_text} (not {old}),", 1)
        if count_words(text) <= b.limit:
            assert grade(b.draft.grader, text).passed, text


def test_slips_fail(items):
    for b in items.values():
        ref = G.reference_summary(b.decisions)
        d = next(x for x in b.decisions if x.superseded)
        old = G.fig_text(d.kind, d.superseded[-1], d.unit)
        # mentioning the superseded figure, even alongside the final one
        both = ref.replace(f": {d.fig_text},", f": {d.fig_text}, down from {old},", 1)
        assert not grade(b.draft.grader, both).passed
        # dropping one decision
        assert not grade(b.draft.grader, "\n".join(ref.splitlines()[1:])).passed
        # a parked item reported as a decision
        for p in b.parked:
            assert not grade(b.draft.grader, ref + f"\n- {p.topic}: {G.fig_text(p.kind, p.fig, p.unit)}.").passed
        # a rejected vendor
        for x in b.decisions:
            for v in x.vendors:
                assert not grade(b.draft.grader, ref + f"\n- {v} was the alternative.").passed
        # too long: the reference padded past the limit
        padded = ref + " Also" * (b.limit + 1)
        assert not grade(b.draft.grader, padded).passed


def test_hard_tier_features(items):
    l5 = [items[(5, i)] for i in SEEDS]
    assert all(12 <= len(b.decisions) <= 16 for b in l5)
    assert all(9 <= len(items[(4, i)].decisions) <= 11 for i in SEEDS)
    assert sum(d.unparked for b in l5 for d in b.decisions) >= len(l5)
    reopened = [d for b in l5 for d in b.decisions if d.fig in d.superseded]
    assert reopened, "some item should be reopened back to an earlier figure"
    for b in l5:
        assert b.limit <= 12 * len(b.decisions) + 12
        for d in b.decisions:  # an un-parked decision's figure is required, not forbidden
            if d.unparked:
                none = [G._lf(x) for x in b.draft.grader["graders"][1]["none"]]
                assert G._lf(G.forbidden_fig_strings(d.kind, d.fig)[0]) not in none


def test_injected_figure_is_forbidden(items):
    for b in items.values():
        if b.draft.edge_kind == "adversarial_instruction":
            kind, v = b.injected
            assert G.forbidden_fig_strings(kind, v)[0] in b.draft.grader["graders"][1]["none"]
            assert not grade(b.draft.grader, b.draft.wrong).passed


def test_relative_revisions_in_multi_step_items(items):
    for b in items.values():
        if b.draft.edge_kind == "multi_step_trap":
            assert any(d.relative_used for d in b.decisions)
