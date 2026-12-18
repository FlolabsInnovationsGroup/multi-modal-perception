"""qa.notice (tier 1): self-test, determinism, size, and answer formats an everyday reply would use."""
from flobench.gen import _REGISTRY, build_record, item_rng
from flobench.gen import g_qa_notice as G
from flobench.gen.world import MONTHS
from flobench.graders import grade

GEN = _REGISTRY["qa.notice"]  # not discover(): it would import every other generator too
SEEDS = range(40)


def _built(i, seed=2026):
    return G.build(item_rng(seed, GEN.name, 1, i), 1)


def test_levels_and_self_test():
    assert GEN.levels == (1,)
    for i in SEEDS:
        draft, _ = _built(i)
        rec = build_record(GEN, draft, seed=2026, level=1, index=i)
        assert rec["difficulty"] == "easy"


def test_deterministic():
    assert _built(5)[0] == _built(5)[0]
    assert _built(5)[0] != _built(6)[0]


def test_short_paragraph():
    for i in SEEDS:
        draft, _ = _built(i)
        assert len(draft.prompt) < 1_200
        assert draft.max_tokens >= 2_000


def _variants(ask, v):
    if ask == "person":
        return [v, v.upper()]
    if ask == "place":
        return [v, f"the {v}", f"At the {v}"]
    if ask == "price":
        return [f"${v}", f"{v} dollars", f"${v}.00", f"${v} per adult"]
    if ask == "time":
        h, m = v
        h12 = h % 12 or 12
        ap = "am" if h < 12 else "pm"
        mm = f":{m:02d}" if m else ""
        return [f"{h12}{mm}{ap}", f"{h12}{mm} {ap.upper()}", f"{h:02d}:{m:02d}", f"{h12}:{m:02d} {ap[0]}.m."]
    m = MONTHS[v.month - 1]
    return [f"{v.day} {m}", f"{m} {v.day}", f"{m} {v.day}, 2026", f"the {v.day}th of {m}" if v.day in (11, 12, 13)
            or v.day % 10 > 3 or v.day % 10 == 0 else f"{v.day} {m} 2026"]


def test_answer_formats_and_hedging():
    for i in SEEDS:
        draft, meta = _built(i)
        for ok in _variants(meta["ask"], meta["gold"]):
            assert grade(draft.grader, f"From the message.\nAnswer: {ok}").passed, (ok, draft.grader)
        gold = G.show(meta["ask"], meta["gold"])
        old = G.show(meta["ask"], meta["old"])
        assert gold != old
        for bad in (f"Answer: {old}", f"Answer: {gold} or {old}", f"Answer: {old}\nAnswer: {gold}x"):
            assert not grade(draft.grader, bad).passed, bad


def test_gold_is_stated_and_correction_comes_last():
    for i in SEEDS:
        draft, meta = _built(i)
        gold = G.show(meta["ask"], meta["gold"])
        assert gold in draft.prompt
        if meta["edge"] == "contradictory":
            assert draft.prompt.index(G.show(meta["ask"], meta["old"])) < draft.prompt.rindex(gold)
