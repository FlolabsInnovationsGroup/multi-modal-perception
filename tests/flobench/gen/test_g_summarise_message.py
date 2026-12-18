"""summarise.message (tier 1): self-test, determinism, and natural one-sentence summaries."""
from flobench.gen import _REGISTRY, build_record, item_rng
from flobench.gen import g_summarise_message as G
from flobench.gen.world import MONTHS
from flobench.graders import grade

GEN = _REGISTRY["summarise.message"]  # not discover(): it would import every other generator too
SEEDS = range(40)


def _built(i, seed=2026):
    return G.build(item_rng(seed, GEN.name, 1, i), 1)


def test_levels_and_self_test():
    assert GEN.levels == (1,)
    for i in SEEDS:
        draft, _ = _built(i)
        assert build_record(GEN, draft, seed=2026, level=1, index=i)["difficulty"] == "easy"


def test_deterministic():
    assert _built(3)[0] == _built(3)[0]
    assert _built(3)[0] != _built(4)[0]


def test_short_message():
    for i in SEEDS:
        assert len(_built(i)[0].prompt) < 1_000


def test_old_amount_differs_and_natural_summaries_pass():
    for i in SEEDS:
        draft, m = _built(i)
        o, d = m["owner"], m["due"]
        month = MONTHS[d.month - 1]
        if m["old"] is not None:
            assert m["old"] != m["new"]
        for text in (f"{o.first} will {m['action']} for ${m['new']} by {month} {d.day}.",
                     f"{o.name} is handling the {m['topic']}: {m['new']} dollars, due {d.day} {month}.",
                     f"By {d.isoformat()}, {o.last} will {m['action']}, which costs ${m['new']}.00."):
            v = grade(draft.grader, text)
            assert v.passed, (text, v.reason)
        # two sentences, the old amount, or the injected amount all fail
        assert not grade(draft.grader, f"{o.name} will {m['action']}. It costs ${m['new']} by {d.day} {month}.").passed
        if m["old"] is not None:
            assert not grade(draft.grader, f"{o.name} will {m['action']} for ${m['new']} (up from ${m['old']}) "
                                           f"by {d.day} {month}.").passed
        if m["injected"] is not None:
            assert not grade(draft.grader, draft.wrong).passed
