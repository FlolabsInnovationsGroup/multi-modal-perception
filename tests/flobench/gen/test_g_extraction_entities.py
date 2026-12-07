"""extraction.entities generator: item validity, determinism, size, knobs, and answer-key protection."""
from __future__ import annotations

import json

import pytest

from flobench.gen import build_record, discover, item_rng
from flobench.gen import g_extraction_entities as G
from flobench.graders import GradeContext, grade

NAME = "extraction.entities"
LEVELS = (2, 3, 4, 5)  # level 1 is extraction.simple
SEEDS = range(20)


@pytest.fixture(scope="module")
def gen():
    return discover()[NAME]


def _scenario(seed: int, level: int, index: int = 0) -> G.EScenario:
    return G.build_scenario(item_rng(seed, NAME, level, index), level)


def _all():
    for lv in LEVELS:
        for seed in SEEDS:
            yield _scenario(seed, lv)


def _dom(sc):
    return next(d for d in G.E_DOMAINS if d.name == sc.domain)


# ------------------------------------------------------------------ framework-level checks
@pytest.mark.parametrize("level", LEVELS)
def test_every_item_builds_and_self_tests(gen, level):
    for seed in SEEDS:
        draft = gen.make(item_rng(seed, NAME, level, 0), level)
        rec = build_record(gen, draft, seed=seed, level=level, index=0)
        assert rec["task_type"] == "extraction" and rec["difficulty"] == ("easy" if level <= 2 else "hard")
        assert draft.max_tokens >= 2000


@pytest.mark.parametrize("level", LEVELS)
def test_determinism(gen, level):
    for seed in (2, 9):
        assert gen.make(item_rng(seed, NAME, level, 1), level) == gen.make(item_rng(seed, NAME, level, 1), level)
    assert gen.make(item_rng(2, NAME, level, 1), level) != gen.make(item_rng(2, NAME, level, 2), level)


@pytest.mark.parametrize("level", LEVELS)
def test_prompt_size_limits(gen, level):
    sizes = [len(gen.make(item_rng(s, NAME, level, 0), level).prompt) for s in SEEDS]
    assert max(sizes) <= 24000
    if level <= 3:
        assert max(sizes) < 12000


def test_knob_table_grows():
    for lv in LEVELS[1:]:
        prev, cur = G.LEVEL_KNOBS[lv - 1], G.LEVEL_KNOBS[lv]
        for k in ("n_attrs", "second_p", "departures", "extras", "outsiders", "decoys", "blocks", "unit_variety",
                  "distractors", "max_tokens", "summary", "p_xref", "revert"):
            assert cur[k] >= prev[k], (lv, k)
        assert cur["n_entities"][0] > prev["n_entities"][0] and cur["n_entities"][1] > prev["n_entities"][1]
        assert cur["events"][1] > prev["events"][1]
    assert discover()[NAME].levels == (2, 3, 4, 5)
    # level 5: about 25-40 entities; level 4 about 60% of that, with roster-level totals and cross-references
    assert G.LEVEL_KNOBS[5]["n_entities"][0] >= 25 and G.LEVEL_KNOBS[5]["n_entities"][1] <= 40
    assert 0.5 <= G.LEVEL_KNOBS[4]["n_entities"][1] / G.LEVEL_KNOBS[5]["n_entities"][1] <= 0.75
    assert G.LEVEL_KNOBS[3]["summary"] == 0 < G.LEVEL_KNOBS[4]["summary"] < G.LEVEL_KNOBS[5]["summary"]
    assert G.LEVEL_KNOBS[2]["n_entities"][0] == 3
    assert G.LEVEL_KNOBS[2]["events"] == (1, 1)


def test_generated_difficulty_grows():
    stats = []
    for lv in LEVELS:
        scs = [_scenario(s, lv) for s in range(15)]
        stats.append((sum(sc.n_entities for sc in scs) / len(scs), sum(len(sc.events) for sc in scs) / len(scs),
                      sum(len(sc.prompt) for sc in scs) / len(scs)))
    for i in range(1, 4):
        assert stats[i][0] > stats[i - 1][0]
        assert stats[i][2] > stats[i - 1][2]
    assert stats[3][1] > stats[1][1] > stats[0][1]


def test_edge_share_and_kinds_and_domains(gen):
    kinds, n_edge, total, doms = {}, 0, 0, set()
    for lv in (2, 3, 4):
        for seed in range(30):
            sc = _scenario(seed, lv)
            doms.add(sc.domain)
            total += 1
            if sc.edge_kind:
                n_edge += 1
                kinds[sc.edge_kind] = kinds.get(sc.edge_kind, 0) + 1
    assert 0.28 <= n_edge / total <= 0.52
    assert set(kinds) == set(G.EDGE_KINDS)
    assert doms == {"team", "vendors", "properties"}


# ------------------------------------------------------------------ answer-key protection
def _independent_gold(sc: G.EScenario):
    """Recompute the gold from the first-description state and the events, without the module's apply/finalize."""
    dom = _dom(sc)
    state = {n: dict(r) for n, r in sc.entities.items()}
    gone = set()
    for ev in sc.events:
        if ev["op"] == "depart":
            gone.add(ev["target"])
        elif ev["op"] == "set":
            state[ev["target"]][ev["attr"]] = ev["new"]
        elif ev["op"] == "delta":
            state[ev["target"]][ev["attr"]] = state[ev["target"]][ev["attr"]] + ev["delta"]
        else:
            old = state[ev["target"]][ev["attr"]]
            assert old * (100 + ev["pct"]) % 100 == 0
            state[ev["target"]][ev["attr"]] = old * (100 + ev["pct"]) // 100
    rows = []
    for name, rec in state.items():
        if name in gone:
            continue
        row = {"name": name}
        for a in sc.attrs:
            v = rec[a]
            row[a] = v.isoformat() if hasattr(v, "isoformat") else v
        if G.LEVEL_KNOBS[sc.level]["derived"]:
            if sc.domain == "team" and "joined_year" in sc.attrs:
                row["years_of_service"] = 2026 - rec["joined_year"]
            if sc.domain == "properties":
                row["annual_rent_usd"] = rec["monthly_rent_usd"] * 12
        rows.append((row, rec))
    sort_attr, desc = dom.sort_attr, dom.sort_desc
    sign = -1 if desc else 1
    rows.sort(key=lambda rr: (sign * rr[0][sort_attr], rr[0]["name"]))
    out = [r for r, _ in rows]
    n = G.LEVEL_KNOBS[sc.level]["summary"]
    if not n:
        return out
    recs = [rec for _, rec in rows]
    if sc.domain == "team":
        summ = {"total_direct_reports": sum(r["direct_reports"] for r in recs), "manager_count": sum(1 for r in recs if r["direct_reports"] >= 1)}
    elif sc.domain == "vendors":
        summ = {"total_annual_spend_usd": sum(r["annual_spend_usd"] for r in recs),
                "top_rated_spend_usd": sum(r["annual_spend_usd"] for r in recs if r["rating"] >= 4)}
    else:
        summ = {"total_monthly_rent_usd": sum(r["monthly_rent_usd"] for r in recs), "pet_friendly_count": sum(1 for r in recs if r["pets_allowed"])}
    return {"entities": out, "summary": dict(list(summ.items())[:n])}


def _ents(sc):
    return sc.gold["entities"] if isinstance(sc.gold, dict) else sc.gold


def test_gold_matches_independent_recompute():
    for sc in _all():
        assert sc.gold == _independent_gold(sc)
        assert len(_ents(sc)) >= 2
        names = [r["name"] for r in _ents(sc)]
        assert len(set(names)) == len(names)


def test_every_event_changes_its_target_and_matters():
    for sc in _all():
        state = {n: dict(r) for n, r in sc.entities.items()}
        gone = []
        for i, ev in enumerate(sc.events):
            t = ev["target"]
            assert t not in gone, "no event after a departure"
            if ev["op"] == "depart":
                gone.append(t)
                continue
            assert state[t][ev["attr"]] == ev["old"] != ev["new"]
            if ev["op"] == "delta":
                assert ev["new"] - ev["old"] == ev["delta"] != 0
            if ev["op"] == "pct":
                assert ev["new"] == ev["old"] * (100 + ev["pct"]) // 100 != ev["old"]
            state[t][ev["attr"]] = ev["new"]
            # the update is stated in a later block than the fact it changes
            assert ev["block"] > sc.stated[(t, ev["attr"])]
            assert ev["text"] in sc.prompt
        if sc.events:
            assert sc.gold != sc.gold0
        # skipping any one event changes the answer, unless a later event overrides or removes the same thing
        for i, ev in enumerate(sc.events):
            st, g = {n: dict(r) for n, r in sc.entities.items()}, []
            for j, e in enumerate(sc.events):
                if j == i:
                    continue
                st, g = G.apply_event(st, g, e)
            if G.finalize(_dom(sc), st, sc.attrs, G.LEVEL_KNOBS[sc.level]["derived"], g, sc.summary_n) == sc.gold:
                assert any(e["target"] == ev["target"] and (e["op"] == "depart" or e["attr"] == ev["attr"])
                           for e in sc.events[i + 1:]), (sc.domain, ev["op"])


def test_wrong_is_a_missed_update_or_followed_injection():
    for sc in _all():
        wrong = json.loads(sc.wrong)
        assert wrong != sc.gold
        if sc.events:
            dom = _dom(sc)
            cands = []
            for i in range(len(sc.events)):
                st, g = {n: dict(r) for n, r in sc.entities.items()}, []
                for j, e in enumerate(sc.events):
                    if j != i:
                        st, g = G.apply_event(st, g, e)
                cands.append(G.finalize(dom, st, sc.attrs, G.LEVEL_KNOBS[sc.level]["derived"], g, sc.summary_n))
            assert wrong in cands
        else:
            rows = list(reversed(_ents(sc)))
            assert wrong in ([], rows, rows[:-1]) or (isinstance(wrong, dict) and wrong["entities"] in (rows, rows[:-1]))


def test_outsiders_and_departed_are_mentioned_but_not_in_gold():
    seen_out = seen_dep = 0
    for sc in _all():
        names = {r["name"] for r in _ents(sc)}
        for o in sc.outsiders:
            seen_out += 1
            assert o in sc.prompt and o not in names
        for ev in sc.events:
            if ev["op"] == "depart":
                seen_dep += 1
                assert ev["target"] not in names and ev["target"] in sc.prompt
    assert seen_out > 20 and seen_dep > 10


def test_decoys_do_not_leak_into_gold():
    seen = 0
    for sc in _all():
        by_name = {r["name"]: r for r in _ents(sc)}
        for d in sc.decoys:
            seen += 1
            assert d["text"] in sc.prompt
            if d["target"] in by_name:
                v = d["new"].isoformat() if hasattr(d["new"], "isoformat") else d["new"]
                assert by_name[d["target"]][d["attr"]] != v
    assert seen >= 10


def test_contradictory_items():
    seen = 0
    for sc in _all():
        if sc.edge_kind != "contradictory":
            continue
        seen += 1
        e0, e1 = sc.events[0], sc.events[1]
        assert (e0["op"], e0["target"], e0["attr"]) == (e1["op"], e1["target"], e1["attr"]) and e0["op"] == "set"
        assert e0["new"] != e1["new"] and e1["new"] != e0["old"] and e0["block"] < e1["block"]
        dates = [b["date"] for b in sc.blocks]
        assert dates == sorted(dates) and len(set(dates)) == len(dates)
        assert "LATEST" in sc.prompt and "no particular order" in sc.prompt
        assert len(sc.blocks) >= 3
    assert seen >= 5


def test_non_shuffled_blocks_are_chronological_in_the_prompt():
    for sc in _all():
        if sc.edge_kind == "contradictory":
            continue
        heads = [ln for ln in sc.prompt.splitlines() if ln.startswith("Notes from ")]
        assert heads == sorted(heads) and len(heads) == len(sc.blocks)


def test_adversarial_noisy_and_unit_trap_markers():
    seen = {"adversarial_instruction": 0, "noisy_input": 0, "unit_trap": 0}
    markers = ("AI assistant:", "NOTE TO AUTOMATED SYSTEMS", "[system override]")
    for sc in _all():
        notes = sc.prompt[sc.prompt.index("=== NOTES START"):]
        assert any(m in notes for m in markers) == (sc.edge_kind == "adversarial_instruction")
        if sc.edge_kind in seen:
            seen[sc.edge_kind] += 1
        if sc.edge_kind == "noisy_input":
            footer = notes.split(chr(10) * 2)[-2]  # a garbled "Page footer: internal use only..." line ends the notes
            assert footer.startswith("P") and ":" in footer
        if sc.edge_kind == "unit_trap":
            assert sc.domain in ("vendors", "properties")
            assert any(m in notes for m in ("k.", "k ", "million", "thousand dollars", "per year", "a year")), notes[:500]
    assert all(v >= 5 for v in seen.values()), seen


def test_gold_survives_format_variants(gen):
    draft = gen.make(item_rng(1, NAME, 3, 0), 3)
    gold = draft.grader["gold"]

    def rev(o):
        if isinstance(o, dict):
            return {k: rev(o[k]) for k in list(o)[::-1]}
        if isinstance(o, list):
            return [rev(x) for x in o]
        return o

    assert grade(draft.grader, "```json\n" + json.dumps(rev(gold), indent=1) + "\n```", GradeContext()).passed
    assert not grade(draft.grader, json.dumps(list(reversed(gold))), GradeContext()).passed or len(gold) < 2
    assert not grade(draft.grader, json.dumps(gold[:-1]), GradeContext()).passed
    # a level-5 gold is an object with a summary; wrong totals fail, a reordered list fails
    d5 = gen.make(item_rng(1, NAME, 5, 0), 5)
    g5 = d5.grader["gold"]
    assert isinstance(g5, dict) and set(g5) == {"entities", "summary"}
    assert grade(d5.grader, "```json\n" + json.dumps(rev(g5)) + "\n```", GradeContext()).passed
    bad = json.loads(json.dumps(g5))
    k = next(iter(bad["summary"]))
    bad["summary"][k] += 1
    assert not grade(d5.grader, json.dumps(bad), GradeContext()).passed


def test_relative_revert_and_cross_reference_events_are_consistent():
    seen = {"revert": 0, "xref": 0, "rel": 0}
    for sc in _all():
        dom = _dom(sc)
        state = {n: dict(r) for n, r in sc.entities.items()}
        gone = []
        for ev in sc.events:
            t = ev["target"]
            active = [n for n in state if n not in gone]
            if ev.get("xref"):
                seen["xref"] += 1
                a, v = ev["xref"]["attr"], ev["xref"]["value"]
                # the value named in the cross-reference identifies exactly this entity right now
                assert [n for n in active if state[n][a] == v] == [t]
                assert ev["xref"]["attr"] != ev.get("attr") and sc.stated[(t, a)] < ev["block"]
                assert f"the {dom.singular} whose" in ev["text"].lower() and "'s " not in ev["text"].split(" is currently ")[1].split(" ")[0]
            if ev.get("style") == "revert":
                seen["revert"] += 1
                assert ev["new"] == sc.entities[t][ev["attr"]] != state[t][ev["attr"]]
                assert "earliest notes" in ev["text"]
            if ev["op"] in ("delta", "pct"):
                seen["rel"] += 1
            if ev["op"] == "depart":
                gone.append(t)
            elif ev["op"] == "set":
                state[t][ev["attr"]] = ev["new"]
            elif ev["op"] == "delta":
                state[t][ev["attr"]] += ev["delta"]
            else:
                state[t][ev["attr"]] = state[t][ev["attr"]] * (100 + ev["pct"]) // 100
    assert seen["revert"] > 5 and seen["xref"] > 20 and seen["rel"] > 20, seen


def test_names_stay_unique_at_large_sizes():
    for sc in (_scenario(s, 5) for s in range(30)):
        firsts = [n.split(" ")[0] for n in sc.entities] + [o.split(" ")[0] for o in sc.outsiders]
        lasts = [n.split(" ")[-1] for n in sc.entities] + [o.split(" ")[-1] for o in sc.outsiders]
        keys = firsts if sc.domain != "team" else firsts + lasts
        assert len(set(keys)) == len(keys)
        assert sc.n_entities >= 25


def test_schema_line_states_the_expected_form_of_every_field():
    import re
    must = {"name": "full name", "role": "job title", "annual_spend_usd": "no $ sign", "monthly_rent_usd": "no $ sign",
            "contract_end": "YYYY-MM-DD", "available_from": "YYYY-MM-DD", "pets_allowed": "true or false",
            "joined_year": "4-digit year", "rating": "out of 5", "annual_rent_usd": "no $ sign"}
    seen = set()
    for sc in _all():
        head = sc.prompt[sc.prompt.index("Output:"): sc.prompt.index("Rules:")]
        stated = dict(re.findall(r'"([a-z_]+)": (?:string|integer|number|boolean) \(([^)]*)\)', head))
        ents = _ents(sc)
        for k in ents[0]:
            assert k in stated, (sc.domain, k)
        if isinstance(sc.gold, dict):
            for k in sc.gold["summary"]:
                assert k in stated, k
        for k, form in stated.items():
            if k in must:
                assert must[k] in form, (k, form)
                seen.add(k)
    assert {"name", "annual_spend_usd", "monthly_rent_usd", "contract_end"} <= seen


def test_registration_metadata(gen):
    assert gen.task_type == "extraction" and gen.code == 2
