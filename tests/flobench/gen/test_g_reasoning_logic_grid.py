"""reasoning.logic_grid: self-test, determinism, size, knobs, uniqueness and an independent check.

The independent check reads the PROMPT TEXT: it parses every clue back into a predicate, verifies
it against the hidden solution, and on small grids brute-forces every arrangement to confirm that
the printed clues (minus a withdrawn one) have exactly one solution and that it gives the key.
"""
import itertools
import re
from functools import lru_cache

import pytest

from flobench.gen import _REGISTRY, build_record, item_rng
from flobench.gen import g_reasoning_logic_grid as G
from flobench.graders import grade

SEEDS = range(20)
LEVELS = tuple(G.KNOBS)  # tiers 3-5: small, mid-size and large grids
NAME = "reasoning.logic_grid"


@lru_cache(maxsize=None)
def _item(seed: int, level: int, index: int = 0):
    """Same as the registered make(), but reuses the cached puzzle (generation is the slow part)."""
    draft = G.to_draft(*_puzzle(seed, level, index), level)
    return draft, build_record(_REGISTRY[NAME], draft, seed=seed, level=level, index=index)


def _puzzle(seed: int, level: int, index: int = 0):
    return _puzzle_cached(seed, level, index)  # one cache key however the index is passed


@lru_cache(maxsize=None)
def _puzzle_cached(seed: int, level: int, index: int):
    return G.build_puzzle(item_rng(seed, NAME, level, index), level)


# ---------------------------------------------------------------- text parser

class Parsed:
    def __init__(self, prompt: str):
        self.n = int(re.match(r"^(\d+) friends", prompt)[1])
        label_to_key = {v["label"]: k for k, v in G.CATEGORIES.items()}
        self.cats, self.values = [], []
        for m in re.finditer(r"^- ([\w ]+): (.+)$", prompt, re.M):
            self.cats.append(label_to_key[m[1]])
            self.values.append([v.strip() for v in m[2].split(",")])
        np_map, pred_map = {}, {}
        for c, key in enumerate(self.cats):
            spec = G.CATEGORIES[key]
            for v in self.values[c]:
                np_map[spec["np"].format(v=v).lower()] = (c, v)
                pred_map[spec["pred"].format(v=v).lower()] = ((c, v), False)
                pred_map[spec["neg"].format(v=v).lower()] = ((c, v), True)
        self.np_map, self.pred_map = np_map, pred_map
        alt = lambda keys: "|".join(re.escape(k) for k in sorted(keys, key=len, reverse=True))  # noqa: E731
        self.NP, self.PRED = f"({alt(np_map)})", f"({alt(pred_map)})"
        body = prompt.split("\nClues:\n", 1)[1].split("\n\n", 1)[0]
        self.clues = [re.match(r"^\d+\. (.*)$", ln)[1] for ln in body.splitlines()]
        m = re.search(r"clue (\d+) is a misprint and must be ignored", prompt)
        self.withdrawn = int(m[1]) if m else None
        self.preds = [self.clue(t) for t in self.clues]
        self.questions = re.findall(r"^(?:Question: |\([abc]\) )(.+)$", prompt, re.M)

    def clause(self, s: str):
        """(predicate over {(cat, value): house}, set of categories used)."""
        s = s.strip().lower()
        n, NP = self.n, self.NP
        if m := re.fullmatch(NP + r" (does not live|lives) in house (\d+)", s):
            a, neg, h = self.np_map[m[1]], m[2] == "does not live", int(m[3]) - 1
            return (lambda H: (H[a] == h) != neg), {a[0]}
        if m := re.fullmatch(NP + r" does not live in either end house", s):
            a = self.np_map[m[1]]
            return (lambda H: H[a] not in (0, n - 1)), {a[0]}
        if m := re.fullmatch(NP + r" lives in one of the two end houses", s):
            a = self.np_map[m[1]]
            return (lambda H: H[a] in (0, n - 1)), {a[0]}
        if m := re.fullmatch(NP + r" lives somewhere to the left of " + NP, s):
            a, b = self.np_map[m[1]], self.np_map[m[2]]
            return (lambda H: H[a] < H[b]), {a[0], b[0]}
        if m := re.fullmatch(NP + r" lives directly to the left of " + NP, s):
            a, b = self.np_map[m[1]], self.np_map[m[2]]
            return (lambda H: H[a] + 1 == H[b]), {a[0], b[0]}
        if m := re.fullmatch(NP + r" and " + NP + r" are next-door neighbours", s):
            a, b = self.np_map[m[1]], self.np_map[m[2]]
            return (lambda H: abs(H[a] - H[b]) == 1), {a[0], b[0]}
        if m := re.fullmatch(NP + r" and " + NP + r" are not next-door neighbours", s):
            a, b = self.np_map[m[1]], self.np_map[m[2]]
            return (lambda H: abs(H[a] - H[b]) != 1), {a[0], b[0]}
        if m := re.fullmatch(r"there is exactly one house between " + NP + r" and " + NP, s):
            a, b = self.np_map[m[1]], self.np_map[m[2]]
            return (lambda H: abs(H[a] - H[b]) == 2), {a[0], b[0]}
        if m := re.fullmatch(NP + " " + self.PRED, s):
            a, (b, neg) = self.np_map[m[1]], self.pred_map[m[2]]
            return (lambda H: (H[a] == H[b]) != neg), {a[0], b[0]}
        raise AssertionError(f"unparsed clause: {s!r}")

    def clue(self, text: str):
        if m := re.fullmatch(r"Either (.+) or (.+), but not both\.", text):
            (f, c1), (g, c2) = self.clause(m[1]), self.clause(m[2])
            return (lambda H: f(H) != g(H)), c1 | c2
        if m := re.fullmatch(r"If (.+), then (.+)\.", text):
            (f, c1), (g, c2) = self.clause(m[1]), self.clause(m[2])
            return (lambda H: (not f(H)) or g(H)), c1 | c2
        return self.clause(text.rstrip("."))

    def solutions(self, limit: int = 2):
        """Brute force over all arrangements, category by category, checking clues as soon as possible."""
        active = [p for i, p in enumerate(self.preds, 1) if i != self.withdrawn]
        k, n = len(self.cats), self.n
        by_depth = [[f for f, cs in active if max(cs) == d] for d in range(k)]
        found = []

        def rec(d, H):
            if d == k:
                found.append(dict(H))
                return
            for perm in itertools.permutations(range(n)):
                for v, h in zip(self.values[d], perm):
                    H[(d, v)] = h
                if all(f(H) for f in by_depth[d]):
                    rec(d + 1, H)
                    if len(found) >= limit:
                        return

        rec(0, {})
        return found

    def answer(self, H) -> list:
        out = []
        for q in self.questions:
            for c, key in enumerate(self.cats):
                pat = re.escape(G.CATEGORIES[key]["ask"]).replace(re.escape("{who}"), "(.+)")
                if m := re.fullmatch(pat, q):
                    break
            else:
                raise AssertionError(q)
            who = m[1].lower()
            if mm := re.fullmatch(r"the person in house (\d+)", who):
                house = int(mm[1]) - 1
            elif mm := re.fullmatch(r"the person who lives directly to the right of (.+)", who):
                house = H[self.np_map[mm[1]]] + 1
            else:
                house = H[self.np_map[who]]
            out.append(next(v for v in self.values[c] if H[(c, v)] == house))
        return out


def _hidden(pz) -> dict:
    return {(c, pz.values[c][v]): pz.sol[pz.var(c, v)] for c in range(len(pz.cats)) for v in range(pz.n)}


# ---------------------------------------------------------------- tests

@pytest.mark.parametrize("level", LEVELS)
def test_every_seed_builds_and_self_tests(level):
    for seed in SEEDS:
        draft, rec = _item(seed, level)
        assert draft.grader["type"] == "regex"
        assert (draft.case_class == "edge") == (draft.edge_kind is not None)


@pytest.mark.parametrize("level", LEVELS)
def test_solver_finds_exactly_one_solution(level):
    for seed in SEEDS:
        pz, edge = _puzzle(seed, level)
        solver = G.Solver(pz.n, len(pz.cats))
        sols = solver.solve(pz.clues, limit=3)
        assert len(sols) == 1 and sols[0] == pz.sol
        if pz.withdrawn:  # with the misprint the puzzle is contradictory
            assert solver.solve(pz.shown, limit=1) == []


@pytest.mark.parametrize("level", LEVELS)
def test_printed_clues_hold_on_hidden_solution(level):
    for seed in SEEDS:
        pz, _ = _puzzle(seed, level)
        draft, _ = _item(seed, level)
        p = Parsed(draft.prompt)
        H = _hidden(pz)
        for i, (f, _) in enumerate(p.preds, 1):
            assert f(H) == (i != p.withdrawn), f"seed {seed} clue {i}: {p.clues[i - 1]}"
        assert p.withdrawn == pz.withdrawn
        key = p.answer(H)
        assert grade(draft.grader, "Answer: " + ", ".join(key)).passed


@pytest.mark.parametrize("level", (3,))
def test_brute_force_uniqueness_from_text(level):
    for seed in SEEDS:
        draft, _ = _item(seed, level)
        p = Parsed(draft.prompt)
        sols = p.solutions(limit=2)
        assert len(sols) == 1, f"seed {seed}: {len(sols)} solutions"
        assert grade(draft.grader, "Answer: " + ", ".join(p.answer(sols[0]))).passed


def test_clue_set_is_near_minimal():
    """Without spare clues, no single clue can be shown redundant within the solver's search budget."""
    for level in (4, 5):
        for seed in range(5):
            pz, _ = _puzzle(seed, level)
            solver = G.Solver(pz.n, len(pz.cats))
            for i in range(len(pz.clues)):
                sols = solver.solve(pz.clues[:i] + pz.clues[i + 1:], 2, G.SEARCH_BUDGET)
                assert sols is None or len(sols) == 2


def test_asked_cells_need_long_deduction():
    """At tiers 4-5 the asked cells are pinned later in the deduction than a typical cell."""
    for level in (4, 5):
        asked, every = [], []
        for seed in SEEDS:
            pz, _ = _puzzle(seed, level)
            depth = G.Solver(pz.n, len(pz.cats)).depths(pz.clues)
            every += depth
            for ident, c in pz.questions_spec:
                house = pz.sol[ident[1]] + (1 if ident[0] == "right_of" else 0) if ident[0] != "house" else ident[1]
                asked.append(depth[pz.at(c, house)])
        assert sum(asked) / len(asked) > sum(every) / len(every)


def test_mostly_indirect_clues_at_top_tiers():
    for level in (4, 5):
        clues = [c for s in SEEDS for c in _puzzle(s, level)[0].clues]
        assert sum(G._is_direct(c) for c in clues) / len(clues) < 0.1


def test_grader_rejects_hedging_and_accepts_variants():
    draft, _ = _item(0, 4)
    gold = re.search(r"^Answer: (.+)$", draft.reference, re.M)[1]
    vals = [v.strip() for v in gold.split(",")]
    ok = [f"Answer: {gold}", f"**Answer:** {gold.upper()}", f"reasoning...\nAnswer: {vals[0]}; {vals[1]}.",
          f"Answer: the {vals[0]}, {vals[1]}"]
    for out in ok:
        assert grade(draft.grader, out).passed, out
    wrong_vals = re.search(r"Answer: (.+)$", draft.wrong, re.M)[1]
    bad = [f"Answer: {gold}\nAnswer: {wrong_vals}", f"Answer: {gold} or {wrong_vals}", f"Answer: {vals[0]}",
           draft.wrong]
    for out in bad:
        assert not grade(draft.grader, out).passed, out


def test_determinism():
    gen = _REGISTRY[NAME]
    for level in LEVELS:
        assert gen.make(item_rng(5, NAME, level, 2), level) == gen.make(item_rng(5, NAME, level, 2), level)


@pytest.mark.parametrize("level", LEVELS)
def test_prompt_size_limits(level):
    for seed in SEEDS:
        draft, _ = _item(seed, level)
        assert len(draft.prompt) <= (12_000 if level <= 3 else 24_000)
        assert draft.max_tokens >= 2000


def test_knobs_grow_with_level():
    for key in ("indirect", "compound", "cells", "max_tokens"):
        vals = [G.KNOBS[lv][key] for lv in LEVELS]
        assert vals == sorted(vals) and vals[0] < vals[-1], key
    cells = [G.KNOBS[lv]["n"] * G.KNOBS[lv]["k"] for lv in LEVELS]
    assert cells == sorted(cells) and cells[0] < cells[-1]
    spare = [G.KNOBS[lv]["spare"] for lv in LEVELS]
    assert spare == sorted(spare, reverse=True)
    clues = [sum(len(_puzzle(s, lv)[0].clues) for s in SEEDS) for lv in LEVELS]
    assert clues == sorted(clues)


def test_edge_share_and_kinds():
    drafts = [_item(s, lv)[0] for lv in LEVELS for s in SEEDS]
    share = sum(d.case_class == "edge" for d in drafts) / len(drafts)
    assert 0.25 <= share <= 0.55
    assert {d.edge_kind for d in drafts if d.edge_kind} == set(G.EDGE_KINDS)


def test_registered_tiers():
    assert _REGISTRY[NAME].levels == (3, 4, 5)
    for seed in range(3):
        assert _item(seed, 3)[1]["difficulty"] == "hard"
