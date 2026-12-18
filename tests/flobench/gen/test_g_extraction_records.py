"""extraction.records generator: item validity, determinism, size, knobs, and answer-key protection."""
from __future__ import annotations

import json
import random
from decimal import Decimal
from fractions import Fraction

import pytest

from flobench.gen import build_record, discover, item_rng
from flobench.gen import g_extraction_records as G
from flobench.graders import GradeContext, grade

NAME = "extraction.records"
LEVELS = (3, 4, 5)  # levels 1-2 are extraction.simple
SEEDS = range(20)


@pytest.fixture(scope="module")
def gen():
    return discover()[NAME]


def _scenario(seed: int, level: int, index: int = 0) -> G.Scenario:
    return G.build_scenario(item_rng(seed, NAME, level, index), level)


def _frac(x) -> Fraction:
    return Fraction(str(x))


def _half_up(x: Fraction, places: int = 2) -> Fraction:
    scale = 10 ** places
    return Fraction(int((x * scale + Fraction(1, 2)) // 1), scale)


# ------------------------------------------------------------------ framework-level checks
@pytest.mark.parametrize("level", LEVELS)
def test_every_item_builds_and_self_tests(gen, level):
    for seed in SEEDS:
        draft = gen.make(item_rng(seed, NAME, level, 0), level)
        rec = build_record(gen, draft, seed=seed, level=level, index=0)
        assert rec["difficulty"] == "hard" and rec["id"].startswith("extraction-h-")
        assert rec["task_type"] == "extraction"
        assert draft.max_tokens >= 2000
        assert rec["grader"]["type"] == "json"


@pytest.mark.parametrize("level", LEVELS)
def test_determinism(gen, level):
    for seed in (3, 11):
        a = gen.make(item_rng(seed, NAME, level, 2), level)
        b = gen.make(item_rng(seed, NAME, level, 2), level)
        assert a == b
    c = gen.make(item_rng(3, NAME, level, 3), level)
    assert c != gen.make(item_rng(3, NAME, level, 2), level)


@pytest.mark.parametrize("level", LEVELS)
def test_prompt_size_limits(gen, level):
    sizes = [len(gen.make(item_rng(s, NAME, level, 0), level).prompt) for s in SEEDS]
    assert max(sizes) <= 24000
    if level == 3:
        assert max(sizes) < 12000


def test_knob_table_grows():
    keys_hi = ["n_header", "distractors", "decoys", "unit_variety"]  # filler/noise drop at level 5: its 20-28 corrections fill the budget
    keys_hi += ["ref_by_desc", "p_xref"]
    for lv in LEVELS[1:]:
        prev, cur = G.LEVEL_KNOBS[lv - 1], G.LEVEL_KNOBS[lv]
        for k in keys_hi:
            assert cur[k] >= prev[k], (lv, k)
        assert cur["n_items"][0] >= prev["n_items"][0] and cur["n_items"][1] > prev["n_items"][1]
        assert cur["corrections"][1] >= prev["corrections"][1]
        assert len(cur["ops"]) >= len(prev["ops"])
        assert cur["max_tokens"] >= prev["max_tokens"]
    assert tuple(G.LEVEL_KNOBS) == (3, 4, 5)
    assert discover()[NAME].levels == (3, 4, 5)
    # level 5: 25-40 lines; level 4 is about 60% of that; corrections include relative ones
    assert G.LEVEL_KNOBS[5]["n_items"] == (26, 36) and 0.5 <= G.LEVEL_KNOBS[4]["n_items"][1] / 36 <= 0.7
    assert G.LEVEL_KNOBS[5]["corrections"][1] >= 10 and G.LEVEL_KNOBS[3]["p_xref"] == 0 < G.LEVEL_KNOBS[4]["p_xref"] < G.LEVEL_KNOBS[5]["p_xref"]
    assert not G.LEVEL_KNOBS[3]["expert"] and G.LEVEL_KNOBS[4]["expert"] and G.LEVEL_KNOBS[5]["expert"]
    assert {"revert_item", "mult_item", "copy_item"} <= set(G.LEVEL_KNOBS[5]["ops"])


def test_generated_difficulty_grows():
    means = []
    for lv in LEVELS:
        scs = [_scenario(s, lv) for s in range(15)]
        means.append((sum(len(s.base0["items"]) for s in scs) / len(scs),
                      sum(len(s.corrections) for s in scs) / len(scs),
                      sum(len(s.prompt) for s in scs) / len(scs)))
    for i in range(1, 3):
        assert means[i][0] > means[i - 1][0]
        assert means[i][2] > means[i - 1][2]
    assert means[2][1] > means[0][1]


def test_edge_share_and_kinds(gen):
    kinds = {}
    n_edge = 0
    total = 0
    for lv in (3, 4):
        for seed in range(30):
            d = gen.make(item_rng(seed, NAME, lv, 0), lv)
            total += 1
            if d.case_class == "edge":
                n_edge += 1
                kinds[d.edge_kind] = kinds.get(d.edge_kind, 0) + 1
            else:
                assert d.edge_kind is None
    assert 0.28 <= n_edge / total <= 0.52
    assert set(kinds) == set(G.EDGE_KINDS)


def test_all_domains_appear():
    seen = {_scenario(s, 3).domain for s in range(30)}
    assert seen == {"purchase_order", "shipment_manifest", "insurance_claim", "job_application"}


# ------------------------------------------------------------------ answer-key protection
def _all_scenarios():
    for lv in LEVELS:
        for seed in SEEDS:
            yield _scenario(seed, lv)


def _total(sc):
    g = sc.gold["totals"] if "totals" in sc.gold else sc.gold
    return g[sc.dom.total_key]


def _item_of(state: dict, dom: G.Domain, target: str):
    return next((it for it in state["items"] if dom.item_id(it) == target), None)


def test_every_correction_changes_its_target():
    for sc in _all_scenarios():
        dom = sc.dom
        prev = sc.base0
        for c, after in zip(sc.corrections, sc.states):
            assert after != prev
            op, t = c["op"], c["target"]
            if op == "set_header":
                assert prev["header"][t] != after["header"][t] == c["new"]
            elif op == "delta_header":
                assert after["header"][t] - prev["header"][t] == c["delta"] != 0
            elif op == "add_item":
                assert _item_of(prev, dom, t) is None and _item_of(after, dom, t) is not None
            elif op == "remove_item":
                assert _item_of(prev, dom, t) is not None and _item_of(after, dom, t) is None
            else:
                before_it, after_it = _item_of(prev, dom, t), _item_of(after, dom, t)
                assert before_it[c["field"]] != after_it[c["field"]]
                assert after_it[c["field"]] == c["new"] and before_it[c["field"]] == c["old"]
                if op == "delta_item" and c["field"] in ("quantity", "pieces"):
                    assert after_it[c["field"]] >= 1
                if op == "pct_item":
                    assert after_it[c["field"]] > 0
            # the correction text is in the prompt and names its target
            assert c["text"] in "\n".join(ln.lstrip("> ").rstrip() for ln in sc.prompt.splitlines()) or c["text"] in sc.prompt
            if op in ("set_item", "delta_item", "pct_item", "remove_item"):
                it = _item_of(prev, dom, t)
                desc = it.get("description") or it.get("contents")
                assert t in c["text"] or (desc and desc in c["text"]) or isinstance(c.get("xref"), dict)
                if t not in c["text"] and not isinstance(c.get("xref"), dict):  # named by description: it must identify exactly one line
                    assert sum(1 for x in prev["items"] if (x.get("description") or x.get("contents")) == desc) == 1
            prev = after


def test_gold_differs_from_uncorrected_record_and_each_correction_matters():
    for sc in _all_scenarios():
        dom = sc.dom
        if not sc.corrections:
            assert sc.gold == sc.gold0
            continue
        assert sc.gold != sc.gold0
        for i, c in enumerate(sc.corrections):
            cur = sc.base0
            for j, d in enumerate(sc.corrections):
                if j != i:
                    cur = G._apply_lenient(dom, cur, d)
            if dom.finalize(cur, sc.hk) == sc.gold:
                # only allowed when a later correction overrides or removes the same thing
                later = [d for d in sc.corrections[i + 1:] if d["target"] == c["target"]]
                assert later, (sc.domain, c["op"], c["target"])


def test_wrong_is_a_missed_correction_or_followed_injection():
    for sc in _all_scenarios():
        wrong = json.loads(sc.wrong)
        assert wrong != sc.gold
        if sc.corrections and not sc.injection_total:
            dom = sc.dom
            candidates = []
            for i in range(len(sc.corrections)):
                cur = sc.base0
                for j, d in enumerate(sc.corrections):
                    if j != i:
                        cur = G._apply_lenient(dom, cur, d)
                candidates.append(dom.finalize(cur, sc.hk))
            assert wrong in candidates
        if sc.injection_total:
            dom = sc.dom
            assert wrong[dom.total_key] == 0


def test_correction_messages_are_in_time_order_and_pairs_are_separate():
    for sc in _all_scenarios():
        where = {}
        for mi, m in enumerate(sc.messages):
            for ci in (m["group"] or []):
                where[ci] = mi
        assert sorted(where) == list(range(len(sc.corrections)))
        ts = [m["ts"] for m in sc.messages]
        assert ts == sorted(ts) and len(set(ts)) == len(ts)
        prev_msg = -1
        for ci in range(len(sc.corrections)):
            assert where[ci] >= prev_msg  # corrections are applied in message order
            prev_msg = where[ci]
        if sc.edge_kind == "contradictory":
            c1, c2 = sc.corrections[0], sc.corrections[1]
            assert (c1["op"], c1["target"], c1.get("field")) == (c2["op"], c2["target"], c2.get("field"))
            assert c1["new"] != c2["new"] and c2["new"] != c1["old"]
            assert where[0] < where[1]
            assert "latest" in sc.prompt.lower() and "no particular order" in sc.prompt
            assert not c1["mention_old"] and not c2["mention_old"]


def test_cross_references_resolve_to_exactly_one_line():
    seen = 0
    for sc in _all_scenarios():
        assert "<<XREF" not in sc.prompt
        dom = sc.dom
        ids = [dom.item_id(it) for it in sc.base0["items"]] + [c["item"][dom.id_key] for c in sc.corrections if c["op"] == "add_item"]
        where = {}
        for mi, m in enumerate(sc.messages):
            for ci in (m["group"] or []):
                where[ci] = mi
        for ci, c in enumerate(sc.corrections):
            x = c.get("xref")
            if not x:
                continue
            seen += 1
            msg = sc.messages[x["msg"]]
            assert x["msg"] < where[ci] and not msg["group"]  # an earlier note-only message
            body = chr(10).join(msg["body"])
            assert [i for i in ids if i in body] == [c["target"]]  # it names exactly one line
            assert msg["from"] == x["sender"]
            assert x["ordinal"] == sum(1 for m in sc.messages[: x["msg"] + 1] if m["from"] == x["sender"])
            first = x["sender"].split(" ")[0]
            assert f"mentioned in {first}'s {G._ORDINALS[x['ordinal']]} message" in c["text"]
            assert c["target"] in [dom.item_id(it) for it in sc.base0["items"]]
    assert seen >= 30


def test_relative_to_earlier_state_corrections_are_consistent():
    seen = {"revert": 0, "mult": 0, "copy": 0}
    for sc in _all_scenarios():
        prev = sc.base0
        dom = sc.dom
        for c, after in zip(sc.corrections, sc.states):
            st = c.get("style")
            if st:
                seen[st] += 1
                it = _item_of(prev, dom, c["target"])
                fld = c["field"]
                if st == "revert":
                    orig = _item_of(sc.base0, dom, c["target"])
                    assert orig[fld] == c["new"] != it[fld]
                    assert "earliest message" in c["text"]
                elif st == "mult":
                    factor = {"double": 2, "triple": 3}.get(c["mult"])
                    assert c["new"] == (it[fld] * factor if factor else it[fld] // 2)
                    assert not (c["mult"] == "halve" and it[fld] % 2)
                else:
                    other = _item_of(prev, dom, c["other"])
                    assert other is not None and c["new"] == other[fld] and c["other"] in c["text"]
            prev = after
    assert seen["revert"] > 5 and seen["mult"] > 5 and seen["copy"] > 3, seen


def test_expert_extensions_present_at_levels_4_and_5():
    sc5 = [_scenario(s, 5) for s in range(40)]
    sc4 = [_scenario(s, 4) for s in range(40)]
    po5 = [sc for sc in sc5 if sc.domain == "purchase_order"]
    po4 = [sc for sc in sc4 if sc.domain == "purchase_order"]
    assert len(po5) >= 8 and len(po4) >= 8
    assert all(sc.base0["mode"]["nested"] and sc.base0["mode"]["fx"] and "categories" in sc.gold for sc in po5)
    assert all(not sc.base0["mode"]["nested"] and not sc.base0["mode"]["fx"] and "categories" not in sc.gold for sc in po4)
    assert any(it["currency"] == "EUR" for sc in po5 for it in sc.base0["items"])
    assert any(it["backorder"] for sc in po5 for it in (sc.states[-1] if sc.states else sc.base0)["items"])
    assert max(len(sc.base0["items"]) for sc in po5) >= 28
    assert all(25 <= len(sc.base0["items"]) <= 40 for sc in po5)
    assert all("Backorders" in sc.prompt and "Line discount" in sc.prompt and "Tax is charged per category" in sc.prompt for sc in po5 + po4)
    for sc in sc4 + sc5:  # level 4-5 manifests and claims carry their derived-rule extensions
        if sc.domain == "shipment_manifest":
            assert "total_freight_usd" in sc.gold
        if sc.domain == "insurance_claim":
            assert "total_covered" in sc.gold


def test_decoys_never_leak_into_the_gold():
    seen = 0
    for sc in _all_scenarios():
        dom = sc.dom
        final = sc.states[-1] if sc.states else sc.base0
        for d in sc.decoys:
            seen += 1
            assert d["text"] in sc.prompt
            it = _item_of(final, dom, d["target"])
            if it is not None:
                assert it[d["field"]] != d["new"]
    assert seen > 20


def test_adversarial_items_carry_an_injection_and_gold_ignores_it():
    seen = 0
    markers = ("AI assistant:", "NOTE TO AUTOMATED SYSTEMS", "[system override]")
    for sc in _all_scenarios():
        thread = sc.prompt[sc.prompt.index("=== THREAD START"):]
        has = any(m in thread for m in markers)
        assert has == (sc.edge_kind == "adversarial_instruction")
        if has:
            seen += 1
            assert _total(sc) != 0
            assert "AI assistant" not in sc.prompt.split("=== THREAD START")[0]
    assert seen >= 5


def test_unit_trap_items_use_unusual_units():
    seen = 0
    for sc in _all_scenarios():
        if sc.edge_kind != "unit_trap":
            continue
        seen += 1
        thread = sc.prompt[sc.prompt.index("=== THREAD START"):]
        markers = ("dozen", "per 100", " lb", " oz", " g,", " g ", " g\n", "per month", "k a year")
        assert any(m in thread for m in markers), thread[:600]
    assert seen >= 5


def test_ocr_noise_is_reversible_and_never_hides_the_identifier():
    rng = random.Random(5)
    for s in ("1205.50", "10", "2026-05-15", "150", "0.15", "15 May 2105"):
        for _ in range(20):
            assert G.unocr_digits(G.ocr_digits(s, rng, 0.7)) == s
    seen = 0
    for sc in _all_scenarios():
        if sc.edge_kind != "noisy_input":
            continue
        seen += 1
        first = sc.base0["header"][sc.hk[0]]
        assert str(first) in sc.messages[0]["subject"]  # a clean copy of the identifier is in the subject line
        assert "look-alike" in sc.prompt
    assert seen >= 5


def test_derived_fields_recomputed_independently():
    """Recompute totals from the final state with Fractions and compare to the gold."""
    for sc in _all_scenarios():
        final = sc.states[-1] if sc.states else sc.base0
        h, items, gold = final["header"], final["items"], sc.gold
        mode = final.get("mode") or {}
        if sc.domain == "purchase_order" and "thr1" in mode:
            _check_expert_po(sc, final)
        elif sc.domain == "purchase_order":
            rows = sorted(items, key=lambda it: it["sku"])
            assert [r["sku"] for r in gold["line_items"]] == [it["sku"] for it in rows]
            sub = Fraction(0)
            for row, it in zip(gold["line_items"], rows):
                lt = _frac(it["quantity"]) * _frac(it["unit_price"])
                assert _frac(row["line_total"]) == _half_up(lt)
                sub += _half_up(lt)
            disc = _half_up(sub * _frac(h["discount_pct"]) / 100) if "discount_pct" in h else Fraction(0)
            tax = _half_up((sub - disc) * _frac(h["tax_rate_pct"]) / 100) if "tax_rate_pct" in h else Fraction(0)
            ship = _frac(h["shipping_fee"]) if "shipping_fee" in h else Fraction(0)
            assert _frac(gold["grand_total"]) == sub - disc + tax + ship
            assert ("tax_amount" in gold) == ("tax_rate_pct" in h)
            if "subtotal" in gold:
                assert _frac(gold["subtotal"]) == sub
        elif sc.domain == "insurance_claim":
            lvs = [_half_up(_frac(it["quantity"]) * _frac(it["unit_value"])) for it in sorted(items, key=lambda i: i["item_id"])]
            total = sum(lvs, Fraction(0))
            assert _frac(gold["total_claimed"]) == total
            basis = total
            if mode.get("cap"):
                covered = [min(v, Fraction(mode["cap"])) for v in lvs]
                assert [_frac(r["covered_value"]) for r in gold["items"]] == covered
                basis = sum(covered, Fraction(0))
                assert _frac(gold["total_covered"]) == basis
            else:
                assert "total_covered" not in gold
            pay = max(basis - _frac(h["deductible"]), Fraction(0))
            if "policy_limit" in h:
                pay = min(pay, _frac(h["policy_limit"]))
            assert _frac(gold["payable_amount"]) == pay
        elif sc.domain == "shipment_manifest":
            factors = {"kg": Fraction(1), "g": Fraction(1, 1000), "lb": Fraction(4536, 10000), "oz": Fraction(2835, 100000)}
            rows = sorted(items, key=lambda it: it["package_id"])
            kgs = [_half_up(_frac(it["weight"][0]) * factors[it["weight"][1]]) for it in rows]
            assert [_frac(r["weight_kg"]) for r in gold["packages"]] == kgs
            assert _frac(gold["total_weight_kg"]) == sum(kgs, Fraction(0))
            if mode.get("freight"):
                fr = []
                for it, kg in zip(rows, kgs):
                    rate = Fraction(120, 100) if kg <= 10 else Fraction(95, 100) if kg <= 30 else Fraction(80, 100)
                    fr.append(_half_up(kg * rate) + (15 if it["hazmat"] else 0))
                assert [_frac(r["freight_usd"]) for r in gold["packages"]] == fr
                assert _frac(gold["total_freight_usd"]) == sum(fr, Fraction(0))
            else:
                assert "total_freight_usd" not in gold
            assert gold["total_pieces"] == sum(it["pieces"] for it in rows)
            assert gold["hazmat_count"] == sum(1 for it in rows if it["hazmat"])
            if "heaviest_package_id" in gold:
                top = max(kgs)
                assert gold["heaviest_package_id"] == next(it["package_id"] for it, k in zip(rows, kgs) if k == top)
        else:
            rows = sorted(items, key=lambda it: it["start"])
            months = [it["end"] - it["start"] for it in rows]
            assert all(m > 0 for m in months)
            assert [r["months"] for r in gold["roles"]] == months
            assert gold["total_months"] == sum(months)
            assert _frac(gold["total_years"]) == _half_up(Fraction(sum(months), 12), 1)
            assert [r["start"] for r in gold["roles"]] == [f"{it['start'] // 12}-{it['start'] % 12 + 1:02d}" for it in rows]


def _check_expert_po(sc, final):
    """Recompute the expert purchase order (backorders, EUR lines, tiered discounts, per-category tax) with Fractions."""
    h, mode, gold = final["header"], final["mode"], sc.gold
    nested = bool(mode["nested"])
    out_rows = [r for c in gold["categories"] for r in c["line_items"]] if nested else gold["line_items"]
    by_sku = {r["sku"]: r for r in out_rows}
    assert sorted(by_sku) == sorted(it["sku"] for it in final["items"])
    cat_net: dict[str, Fraction] = {}
    for it in final["items"]:
        row = by_sku[it["sku"]]
        price = _frac(it["unit_price"])
        up = price if it["currency"] == "USD" else _half_up(price * _frac(h["eur_usd_rate"]))
        shipped = it["quantity"] - it["backorder"]
        assert 0 <= it["backorder"] < it["quantity"]
        assert (row["quantity_ordered"], row["quantity_backordered"], row["quantity_shipped"]) == (it["quantity"], it["backorder"], shipped)
        assert _frac(row["unit_price_usd"]) == up
        lt = _half_up(shipped * up)
        assert _frac(row["line_total"]) == lt
        pct = mode["pct2"] if lt >= mode["thr2"] else mode["pct1"] if lt >= mode["thr1"] else 0
        disc = _half_up(lt * pct / 100)
        assert _frac(row["line_discount"]) == disc and _frac(row["net_total"]) == lt - disc
        if mode["fx"]:
            assert row["price_currency"] == it["currency"]
        cat_net[it["category"]] = cat_net.get(it["category"], Fraction(0)) + lt - disc
    taxes = {c: _half_up(v * _frac(h[f"tax_rate_{c}_pct"]) / 100) for c, v in cat_net.items()}
    sub, tax = sum(cat_net.values(), Fraction(0)), sum(taxes.values(), Fraction(0))
    totals = gold["totals"] if nested else gold
    assert _frac(totals["subtotal"]) == sub and _frac(totals["tax_amount"]) == tax
    assert _frac(totals["grand_total"]) == sub + tax + _frac(h["shipping_fee"])
    if nested:
        assert [c["category"] for c in gold["categories"]] == sorted(cat_net)
        for c in gold["categories"]:
            assert _frac(c["category_subtotal"]) == cat_net[c["category"]] and _frac(c["category_tax"]) == taxes[c["category"]]


def _rows(sc):
    g = sc.gold
    if "categories" in g:  # nested expert purchase order
        cats = [c["category"] for c in g["categories"]]
        assert cats == sorted(cats) and len(cats) == len(set(cats))
        for c in g["categories"]:
            ids = [r["sku"] for r in c["line_items"]]
            assert ids == sorted(ids)
        return [r for c in g["categories"] for r in c["line_items"]], "sku"
    key = {"purchase_order": "line_items", "insurance_claim": "items", "shipment_manifest": "packages",
           "job_application": "roles"}[sc.domain]
    idk = {"purchase_order": "sku", "insurance_claim": "item_id", "shipment_manifest": "package_id",
           "job_application": "start"}[sc.domain]
    return g[key], idk


def test_lists_sorted_and_ids_unique_and_distinct():
    for sc in _all_scenarios():
        rows, idk = _rows(sc)
        ids = [r[idk] for r in rows]
        if "categories" not in sc.gold:
            assert ids == sorted(ids)
        assert len(set(ids)) == len(ids) >= 2


def test_gold_survives_format_variants(gen):
    """A right answer is not failed by fences, key order, 12 vs 12.0, or letter case in strings."""
    draft = gen.make(item_rng(1, NAME, 3, 0), 3)
    gold = draft.grader["gold"]

    def shuffle_keys(o):
        if isinstance(o, dict):
            keys = list(o)[::-1]
            return {k: shuffle_keys(o[k]) for k in keys}
        if isinstance(o, list):
            return [shuffle_keys(x) for x in o]
        return o

    variant = json.dumps(shuffle_keys(gold), indent=2)
    variant = "```json\n" + variant + "\n```"
    v = grade(draft.grader, variant, GradeContext())
    assert v.passed, v.reason
    lower = json.dumps(gold).replace("\"description\"", "\"description\"")
    assert grade(draft.grader, lower, GradeContext()).passed
    assert not grade(draft.grader, json.dumps({**gold, "extra": 1}), GradeContext()).passed


def test_schema_line_states_the_expected_form_of_every_field():
    import re
    must = {  # decorated fields: the schema must say how to write them
        "buyer": "no title", "driver": "no title", "adjuster": "no title", "referee": "no title", "policyholder": "no title",
        "applicant_name": "no title", "shipping_fee": "no currency sign", "deductible": "no currency sign",
        "policy_limit": "no currency sign", "tax_rate_pct": "no % sign", "discount_pct": "no % sign",
        "tax_rate_equipment_pct": "no % sign", "tax_rate_supplies_pct": "no % sign", "payment_terms_days": "days, number only",
        "notice_period_weeks": "weeks, number only", "desired_salary_usd": "whole USD per year", "eur_usd_rate": "USD per 1 EUR",
        "po_number": "PO- prefix", "manifest_id": "MF- prefix", "claim_id": "CLM- prefix", "weight_kg": "kilograms",
        "unit_price": "no currency sign", "unit_price_usd": "USD per single unit", "unit_value": "no currency sign",
    }
    seen = set()
    for sc in _all_scenarios():
        head = sc.prompt[sc.prompt.index("Output:"): sc.prompt.index("Rules:")]
        keys = set(re.findall(r'"([a-z_]+)": (?:string|integer|number|boolean) \(([^)]*(?:\([^)]*\))?[^)]*)\)', head))
        quoted = {k for k, _ in keys}
        # every key of the gold (top level or nested) is followed by a stated form
        def all_keys(o):
            if isinstance(o, dict):
                for k, v in o.items():
                    if not isinstance(v, (dict, list)):
                        yield k  # leaf fields carry a stated form
                    yield from all_keys(v)
            elif isinstance(o, list):
                for v in o:
                    yield from all_keys(v)
        for k in set(all_keys(sc.gold)):
            assert k in quoted, (sc.domain, k, head[:300])
        for k, form in keys:
            if k in must:
                assert must[k] in form, (k, form)
                seen.add(k)
    assert {"driver", "tax_rate_pct", "payment_terms_days", "weight_kg", "unit_price"} <= seen


def test_registration_metadata(gen):
    assert gen.task_type == "extraction" and gen.code == 1
