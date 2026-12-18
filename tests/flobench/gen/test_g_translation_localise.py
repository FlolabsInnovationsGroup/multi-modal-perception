"""translation.localise (levels 2-5): references pass, wrong answers fail, knobs grow, the key is re-derived."""
import random
import re

import pytest

import flobench.gen.g_translation_localise as mod
import flobench.gen.g_translation_sentence  # noqa: F401  (registers translation.sentence)
from flobench.gen import _REGISTRY, LEVEL_DIFFICULTY, TIERS, build_record, item_rng
from flobench.graders import GradeContext, grade

GEN = _REGISTRY["translation.localise"]
SEEDS = range(20)
LEVELS = (2, 3, 4, 5)
ALL_TPLS = mod.TEMPLATES + mod.ADVERSARIAL + (mod.LANGUAGE_LIST,) + mod.LABELS
NAME = "Zara Rossi"


def draft(level, seed):
    return GEN.make(item_rng(2026, GEN.name, level, seed), level)


def note(d, key):
    return int(re.search(rf"{key}=(\d+)", d.notes).group(1))


def langs_of(d):
    return [t.split(":")[1] for t in d.tags if t.startswith("lang:")]


@pytest.fixture(scope="module")
def drafts():
    return {(lv, s): draft(lv, s) for lv in LEVELS for s in SEEDS}


def single(drafts, *kinds):
    return [d for d in drafts.values() if len(langs_of(d)) == 1 and (not kinds or d.edge_kind in kinds)]


def source_lines(d):
    """The English strings of an item, read back from its prompt."""
    body = re.split(r"\n\n(?:Strings|Message):\n", d.prompt, maxsplit=1)[1]
    return [re.sub(r"^(?:\d+\.|[\w.]+:) ", "", line) if "Strings:" in d.prompt else line for line in body.splitlines()]


# ---------------------------------------------------------------- generic contract

def test_registration_covers_levels_2_to_5():
    assert GEN.levels == (2, 3, 4, 5) and GEN.code == 1
    assert _REGISTRY["translation.sentence"].levels == (1,) and _REGISTRY["translation.sentence"].code == 2


@pytest.mark.parametrize("level", LEVELS)
def test_build_record_passes_for_20_seeds(level):
    for s in SEEDS:
        rec = build_record(GEN, draft(level, s), seed=2026, level=level, index=s)
        assert rec["difficulty"] == LEVEL_DIFFICULTY[level] and rec["task_type"] == "translation"
        assert f"tier:{TIERS[level][0]}" in rec["tags"]
        assert rec["id"].startswith(f"translation-{LEVEL_DIFFICULTY[level][0]}-")


def test_determinism():
    for level in LEVELS:
        assert draft(level, 5) == draft(level, 5)
    assert draft(3, 1) != draft(3, 2)


def test_size_limits(drafts):
    for (level, _), d in drafts.items():
        assert len(d.prompt) <= (12_000 if level <= 3 else 24_000)
        assert len(d.prompt) < 6_000
        assert d.max_tokens >= 2000 and (level < 4 or d.max_tokens >= 4000)


def test_knob_table_is_monotonic():
    assert tuple(mod.KNOBS) == (2, 3, 4, 5)
    for lv in range(2, 5):
        a, b = mod.KNOBS[lv], mod.KNOBS[lv + 1]
        for key in ("min_ph", "min_tags", "min_terms", "min_vals", "min_nested", "extra"):
            assert a[key] <= b[key], key
        assert a["n"][0] <= b["n"][0]
        assert a["n_langs"][1] <= b["n_langs"][1]
        assert a["numeric_dates"] <= b["numeric_dates"]
        assert a["label_slack"] >= b["label_slack"]
        assert a["amount"][1] <= b["amount"][1]
    for lv in (2, 3):
        assert "ja" not in mod.KNOBS[lv]["langs"]
    assert "ja" in mod.KNOBS[4]["langs"]
    assert mod.KNOBS[4]["n_langs"] == (2, 2) and mod.KNOBS[5]["n_langs"] == (3, 3)
    assert 10 <= mod.KNOBS[5]["n"][0] <= mod.KNOBS[5]["n"][1] <= 14
    need4, need5 = mod.KNOBS[4]["need"], mod.KNOBS[5]["need"]
    assert set(need5) == {"icu", "deep", "dnt", "pct", "plterm", "compound", "reorder"}
    for feat, count in need4.items():
        assert count <= need5[feat], feat
    assert sum(need4.values()) < sum(need5.values())
    assert "need" not in mod.KNOBS[2] and "need" not in mod.KNOBS[3]
    # level 4 is about 60% of level 5: strings x languages
    work = lambda k: (sum(mod.KNOBS[k]["n"]) / 2) * mod.KNOBS[k]["n_langs"][0]
    assert 0.45 <= work(4) / work(5) <= 0.75


def test_difficulty_grows_with_level(drafts):
    def mean(level, key):
        """Per item; the things to get right in every language count once per language."""
        typical = [d for (lv, _), d in drafts.items() if lv == level and d.edge_kind != "boundary"]
        scale = (lambda d: note(d, "languages")) if key in ("strings", "tags", "values", "placeholders") else (lambda d: 1)
        return sum(note(d, key) * scale(d) for d in typical) / len(typical)

    for key in ("checks", "strings", "tags", "values", "languages"):
        means = [mean(lv, key) for lv in LEVELS]
        assert means == sorted(means), (key, means)
        assert means[0] < means[-1]
    placeholders = [mean(lv, "placeholders") for lv in LEVELS]
    assert placeholders == sorted(placeholders) and placeholders[0] == 0 and placeholders[-1] >= 6
    assert mean(5, "checks") >= 5 * mean(2, "checks")
    assert mean(5, "terms") > mean(2, "terms")


def test_edge_share_and_kinds(drafts):
    edge = [d for d in drafts.values() if d.case_class == "edge"]
    assert 0.25 <= len(edge) / len(drafts) <= 0.55
    assert {d.edge_kind for d in edge} == set(mod.EDGE_KINDS)


def test_languages(drafts):
    seen = {lv: set() for lv in LEVELS}
    for (lv, _), d in drafts.items():
        seen[lv] |= set(langs_of(d))
    assert seen[2] <= {"de", "fr", "es"} and seen[3] <= {"de", "fr", "es"}
    assert {"de", "fr", "es", "ja"} == seen[5] | seen[4]
    for (lv, _), d in drafts.items():
        assert len(langs_of(d)) == {2: 1, 3: 1, 4: 2, 5: 3}[lv]
        if lv >= 4:
            assert "ja" in langs_of(d)


# ---------------------------------------------------------------- what each tier looks like

def test_level_2_is_a_short_message_with_a_name_a_date_and_an_amount(drafts):
    items = [d for (lv, _), d in drafts.items() if lv == 2 and d.edge_kind is None]
    assert items
    for d in items:
        assert "Message:\n" in d.prompt and "Strings:" not in d.prompt
        msg = d.prompt.split("Message:\n")[1]
        assert len(msg.splitlines()) == 1 and len(msg) < 200
        assert re.search(r"[A-Z][a-z]+ [A-Z][a-z]+", msg)  # a person's name
        assert re.search(r"(?:January|February|March|April|May|June|July|August|September|October|November|December)"
                         r" \d+, \d{4}|\d\d/\d\d/\d{4}", msg)
        m = re.search(r"€([\d,]+\.\d\d)", msg)
        assert m and float(m.group(1).replace(",", "")) < 1000
        assert "{" not in msg and "<" not in msg and "%" not in msg


def test_level_3_is_ui_strings_with_placeholders(drafts):
    for (lv, _), d in drafts.items():
        if lv == 3 and d.edge_kind is None:
            assert note(d, "strings") == 4 and note(d, "placeholders") >= 3
            assert note(d, "tags") <= 6  # light markup only


def test_level_4_has_nested_markup_glossary_locale_formats_and_icu(drafts):
    for (lv, _), d in drafts.items():
        if lv == 4 and d.edge_kind is None:
            src = "\n".join(source_lines(d))
            assert re.search(r"<b>[^\n]*<a href=[^\n]*</a>[^\n]*</b>", src) or "<b><a" in src
            assert note(d, "terms") >= 2 and note(d, "values") >= 4 and "translate '" in d.prompt
            assert note(d, "icu") >= 1 and note(d, "deep") >= 1 and note(d, "dnt") >= 1
            assert len(langs_of(d)) == 2 and note(d, "strings") == 10


def test_level_5_is_a_multi_locale_localisation_batch(drafts):
    for (lv, _), d in drafts.items():
        if lv == 5 and d.edge_kind is None:
            langs = langs_of(d)
            assert 11 <= note(d, "strings") <= 14 and note(d, "languages") == len(langs) == 3
            assert d.reference.count("[ja]\n") == 1
            for l in langs:
                assert f"[{l}]\n" in d.reference
            assert "Every language gets its own block" in d.prompt
            assert note(d, "icu") >= 3 and note(d, "deep") >= 1 and note(d, "dnt") >= 1
            src = "\n".join(source_lines(d))
            assert "{count, plural," in src or "{files, plural," in src or "{days, plural," in src
            assert re.search(r"\d+\.\d%", src)  # a percentage
            assert "Do-not-translate list" in d.prompt and "ICU messages" in d.prompt
            assert "may swap places" in d.prompt  # numbered placeholders that move with the word order
            assert re.search(r"[A-Za-z]+s are pending", src) or "are pending" in src


def test_feature_needs_are_met_in_every_item(drafts):
    for (lv, seed), d in drafts.items():
        if lv < 4 or d.edge_kind == "boundary":
            continue
        src = "\n".join(source_lines(d))
        need = mod.KNOBS[lv]["need"]
        assert note(d, "icu") >= need["icu"] and note(d, "deep") >= need["deep"] and note(d, "dnt") >= need["dnt"]
        assert re.search(r"\d+\.\d%", src), (lv, seed)  # pct
        if need.get("plterm"):
            assert "are pending" in src
        if need.get("compound"):
            assert re.search(r"Open the \w+ settings", src)
        if need.get("reorder"):
            assert "%3$s" in src


def test_level_4_is_about_60_percent_of_level_5(drafts):
    def work(level):
        items = [d for (lv, _), d in drafts.items() if lv == level and d.edge_kind is None]
        return sum(note(d, "strings") * note(d, "languages") for d in items) / len(items)

    assert 0.45 <= work(4) / work(5) <= 0.75


# ---------------------------------------------------------------- the string bank

def ctx_for(tpl, lang, term=None, seed=0):
    rng = random.Random(seed)
    c = mod.Ctx(lang=lang, brands={"B": "Orbit Sync", "B2": "TidePlan"}, terms={}, vals={}, numeric_dates=0.5,
                rng=rng, names={"N": NAME})
    if term:
        c.terms[tpl.key] = term
    return c


def test_template_slots_are_the_same_in_every_language():
    for tpl in ALL_TPLS:
        want_ph = sorted(mod.placeholders(tpl.en))
        want_tags = sorted(mod.tag_tokens(tpl.en))
        want_slots = sorted(m[0] for m in mod.SLOT_RE.findall(tpl.en) if not m[1])
        for lang in mod.LANG:
            text = getattr(tpl, lang)
            assert sorted(mod.placeholders(text)) == want_ph, (tpl.key, lang)
            assert sorted(mod.tag_tokens(text)) == want_tags, (tpl.key, lang)
            got_slots = sorted(m[0] for m in mod.SLOT_RE.findall(text) if not m[1])
            assert got_slots == want_slots, (tpl.key, lang)
            assert bool(tpl.terms) == any(m[1] for m in mod.SLOT_RE.findall(tpl.en)), tpl.key
            assert bool(tpl.terms) == any(m[1] for m in mod.SLOT_RE.findall(text)), (tpl.key, lang)


def test_tiers_of_the_bank():
    assert {t.tier for t in mod.TEMPLATES} == {0, 1, 2, 3}
    for t in mod.TEMPLATES:
        if t.tier == 0:  # short messages: a name, a date and an amount, no markup, no placeholders
            slots = [m[0] for m in mod.SLOT_RE.findall(t.en)]
            assert "N" in slots and "date" in slots and "money" in slots
            assert not mod.placeholders(t.en) and not mod.tag_tokens(t.en)


def test_every_template_renders_for_every_term_and_language():
    for tpl in ALL_TPLS:
        for lang in ("en",) + tuple(mod.LANG):
            for term in tpl.terms or (None,):
                out = mod.render(tpl, lang, ctx_for(tpl, lang if lang != "en" else "de", term))
                assert "[[" not in out and "]]" not in out, (tpl.key, lang, term)
                if "[[N]]" in tpl.en:
                    assert NAME in out
                if term and lang != "en":
                    assert re.search(mod.term_regex(term, lang), out), (tpl.key, lang, term, out)
                if term and lang == "en":
                    assert mod.TERMS[term]["en"] in out


@pytest.mark.parametrize("lang", list(mod.LANG))
def test_every_template_alone_makes_a_valid_item(lang):
    """Reference passes, wrong fails, for each string in each language (several terms and value draws)."""
    for tpl in ALL_TPLS:
        for seed in range(6):
            rng = random.Random(f"{tpl.key}-{lang}-{seed}")
            res = mod._assemble(rng, 3, mod.KNOBS[3], [lang], "boundary" if tpl in mod.LABELS else None,
                                forced=[tpl])
            assert not isinstance(res, str), (tpl.key, lang, seed, res)


def test_reference_never_leaks_english_function_words_or_urls_tripping_the_check():
    leak = re.compile(mod._leak_regex(list(mod.LEAK_WORDS)), re.I)
    for tpl in ALL_TPLS:
        for lang in mod.LANG:
            for term in tpl.terms or (None,):
                out = mod.render(tpl, lang, ctx_for(tpl, lang, term))
                assert not leak.search(out), (tpl.key, lang, leak.search(out).group(0))
                own = re.compile(mod._leak_regex(list(tpl.leak)), re.I) if tpl.leak else None
                if own:
                    assert not own.search(out), (tpl.key, lang, own.search(out).group(0))


def test_glossary_terms_are_unique_and_do_not_contain_each_other():
    for lang in ("de", "fr", "es", "ja"):
        words = {k: (t["ja"] if lang == "ja" else t[lang][0]) for k, t in mod.TERMS.items()}
        for a, wa in words.items():
            assert wa == wa.strip() and "'" not in wa and "’" not in wa
            assert wa.lower() != mod.TERMS[a]["alt"][lang].lower()
            assert wa.lower() not in mod.TERMS[a]["alt"][lang].lower()
            for b, wb in words.items():
                if a != b:
                    assert wb.lower() not in wa.lower(), (lang, a, b)


# ---------------------------------------------------------------- locale values

def test_money_formats():
    v = mod.Val("money", cur="EUR", a=123450)
    assert v.en() == "€1,234.50"
    assert v.loc("de") == "1.234,50 €"
    assert v.loc("fr") == "1 234,50 €"
    assert v.loc("es") == "1234,50 €"  # four-digit amounts have no thousands separator in es-ES
    assert v.loc("ja") == "1,234.50ユーロ"  # euros in a Japanese text (several locales in one item)
    big = mod.Val("money", cur="EUR", a=1234567_89)
    assert big.loc("es") == "1.234.567,89 €" and big.loc("fr") == "1 234 567,89 €"
    yen = mod.Val("money", cur="JPY", a=12800)
    assert yen.en() == "¥12,800" and yen.loc("ja") == "12,800円"


def test_number_and_date_formats():
    n = mod.Val("num", a=12345, b=6)
    assert (n.en(), n.loc("de"), n.loc("fr"), n.loc("es"), n.loc("ja")) == (
        "12,345.6", "12.345,6", "12 345,6", "12.345,6", "12,345.6")
    assert mod.Val("num", a=12345, b=-1).loc("de") == "12.345"
    d = mod.Val("date", a=2026, b=3, c=14)
    assert d.en() == "March 14, 2026"
    assert (d.loc("de"), d.loc("fr"), d.loc("es"), d.loc("ja")) == ("14.03.2026", "14/03/2026", "14/03/2026", "2026年3月14日")
    nd = mod.Val("date", a=2026, b=3, c=5, style="numeric")
    assert nd.en() == "03/05/2026" and nd.loc("fr") == "05/03/2026" and nd.loc("de") == "05.03.2026"


@pytest.mark.parametrize("lang", ["de", "fr", "es", "ja"])
def test_loc_pattern_accepts_the_reference_and_rejects_english(lang):
    rng = random.Random(7)
    for currency in ("auto", "EUR"):
        for _ in range(200):
            for kind in ("money", "num", "date", "pct"):
                v = mod.make_val(rng, kind, lang, 0.5, currency)
                text = f"Total: {v.loc(lang)}."
                assert re.search(v.loc_pattern(lang), text), (lang, v)
                en_pat = v.en_pattern(lang)
                if en_pat:
                    assert re.search(en_pat, f"Total: {v.en()}."), (lang, v)
                    assert not re.search(en_pat, text), (lang, v, text)
                assert not re.search(v.loc_pattern(lang), f"Total: {v.en()}.") or v.loc(lang) == v.en()


def test_loc_pattern_spaces_and_boundaries():
    v = mod.Val("money", cur="EUR", a=123450)
    for sp in (" ", " ", " ", ""):
        assert re.search(v.loc_pattern("de"), f"a 1.234,50{sp}€ b")
    assert not re.search(v.loc_pattern("de"), "a 11.234,50 € b")  # a different amount
    assert not re.search(v.loc_pattern("de"), "a 1.234,5 € b")
    assert not re.search(v.loc_pattern("de"), "a 1,234.50 € b")
    for sp in (" ", " ", " "):
        assert re.search(v.loc_pattern("fr"), f"a 1{sp}234,50 € b")
    assert not re.search(v.loc_pattern("fr"), "a 1234,50 € b")
    assert not re.search(v.loc_pattern("fr"), "a 1.234,50 € b")
    assert re.search(v.loc_pattern("es"), "a 1234,50 € b") and re.search(v.loc_pattern("es"), "a 1.234,50 € b")
    big = mod.Val("money", cur="EUR", a=5527_83)
    assert re.search(big.loc_pattern("es"), "a 5527,83 €") and re.search(big.loc_pattern("es"), "a 5.527,83 €")
    big5 = mod.Val("money", cur="EUR", a=55277_83)
    assert not re.search(big5.loc_pattern("es"), "a 55277,83 €")  # five digits need the separator
    assert re.search(v.loc_pattern("ja"), "合計1,234.50ユーロ") and not re.search(v.loc_pattern("ja"), "€1,234.50")
    assert re.search(v.en_pattern("ja"), "€1,234.50") and not re.search(v.en_pattern("ja"), "1,234.50ユーロ")
    d = mod.Val("date", a=2026, b=3, c=14)
    assert re.search(d.loc_pattern("de"), "am 14.03.2026.") and not re.search(d.loc_pattern("de"), "am 14.3.2026")
    assert re.search(d.loc_pattern("ja"), "2026年3月14日") and re.search(d.loc_pattern("ja"), "2026年03月14日")
    assert not re.search(d.loc_pattern("ja"), "2026年14月3日")
    yen = mod.Val("money", cur="JPY", a=12800)
    assert re.search(yen.loc_pattern("ja"), "合計12,800円です") and re.search(yen.loc_pattern("ja"), "12,800 円")
    assert not re.search(yen.loc_pattern("ja"), "¥12,800") and re.search(yen.en_pattern("ja"), "¥12,800")


def test_amount_ranges_follow_the_tier():
    rng = random.Random(1)
    small = [mod.make_val(rng, "money", "de", 0, "auto", mod.KNOBS[2]["amount"]).a / 100 for _ in range(200)]
    assert max(small) < 1000 and min(small) >= 15
    big = [mod.make_val(rng, "money", "de", 0, "auto", mod.KNOBS[4]["amount"]).a / 100 for _ in range(200)]
    assert max(big) > 5000


def test_numeric_dates_are_ambiguous_but_never_symmetric():
    rng = random.Random(3)
    for _ in range(300):
        v = mod.make_val(rng, "date", "fr", 1.0)
        assert v.style == "numeric" and v.c <= 12 and v.c != v.b
        assert v.en() != v.loc("fr")


# ---------------------------------------------------------------- counting helpers

def test_exact_count_regex():
    pat = mod._exact(mod._ph_regex("{user_name}"), 2)
    assert re.search(pat, "a {user_name} b {user_name} c")
    assert not re.search(pat, "a {user_name} b")
    assert not re.search(pat, "{user_name}{user_name}{user_name}")
    assert not re.search(mod._exact(mod._ph_regex("{count}"), 1), "x {{count}} y")  # {{count}} is another placeholder
    assert re.search(mod._exact(mod._ph_regex("{{count}}"), 1), "x {{count}} y")
    assert re.search(mod._exact(re.escape("%d"), 1), "line\n%d\nmore")


def test_tag_tree():
    nested, leaves = mod.tag_tree('<b>x <a href="u">y</a></b> and <i>z</i><br>')
    assert nested == [("<b>", "</b>", '<a href="u">', "</a>")]
    assert ('<a href="u">', "</a>") in leaves and ("<i>", "</i>") in leaves and ("<b>", "</b>") not in leaves
    nested2, _ = mod.tag_tree("<b><i>a</i><a href=\"x\">b</a></b>")
    assert len(nested2) == 2


def test_placeholder_and_tag_parsing():
    assert mod.placeholders("a {user_name} %d %s %1$s {{n}} 100%") == ["{user_name}", "%d", "%s", "%1$s", "{{n}}"]
    # the branches of an ICU message are text, not placeholders
    assert mod.placeholders("{role, select, admin {Administrator} other {x}} {user_id}") == ["{user_id}"]
    assert mod.tag_tokens('<b>a</b><br><a href="u">') == ["<b>", "</b>", "<br>", '<a href="u">']


# ---------------------------------------------------------------- the answer key, re-derived from the item

def test_reference_matches_the_source_counts(drafts):
    for (level, seed), d in drafts.items():
        if d.edge_kind == "boundary":
            continue
        src = "\n".join(source_lines(d))
        ref, n_lang = d.reference, len(langs_of(d))
        for tok in set(mod.placeholders(src)):
            assert ref.count(tok) == src.count(tok) * n_lang, (level, seed, tok)
        for tok in set(mod.tag_tokens(src)):
            assert ref.count(tok) == src.count(tok) * n_lang, (level, seed, tok)
        body_lines = [x for x in ref.splitlines() if x.strip() and not re.fullmatch(r"\[[a-z]{2}\]", x)]
        assert len(body_lines) == len(source_lines(d)) * n_lang


def test_glossary_brands_and_values_are_stated_and_present(drafts):
    by_target = {}
    for key, t in mod.TERMS.items():
        for lang in mod.LANG:
            by_target[(lang, t["ja"] if lang == "ja" else t[lang][0])] = key
    for (level, seed), d in drafts.items():
        contains = next((g for g in d.grader["graders"] if g["type"] == "contains"), {})
        for needle in contains.get("all", []):
            assert needle in d.reference, (level, seed, needle)
        for e, t in re.findall(r"translate '([^']+)' as '([^']+)'", d.prompt):
            keys = {k for (l, w), k in by_target.items() if w == t}
            assert keys, t
            assert any(re.search(mod.term_regex(k, l), d.reference) for k in keys for l in langs_of(d)), (level, seed, t)
            assert e not in d.reference.lower()
        for b in mod.BRANDS:
            if b in d.prompt:
                assert b in d.reference
                if contains:
                    assert b in contains["all"]


def test_values_in_reference_are_locale_formatted(drafts):
    for (level, seed), d in drafts.items():
        src = "\n".join(source_lines(d))
        for m in re.finditer(r"€[\d,]+\.\d\d|[¥][\d,]+", src):
            assert m.group(0) not in d.reference
        for m in re.finditer(r"(?:January|February|March|April|May|June|July|August|September|October|November|"
                             r"December) \d+, \d{4}", src):
            assert m.group(0) not in d.reference
        if langs_of(d) == ["de"]:
            assert not re.search(r"\d{1,2}/\d{1,2}/\d{4}", d.reference)
        if "ja" not in langs_of(d):  # an English percentage (12.5%) must not survive in German, French or Spanish
            for m in re.finditer(r"\d+\.\d%", src):
                assert m.group(0) not in d.reference
        if len(langs_of(d)) > 1:
            assert "[ja]" in d.reference and re.search(r"\d{4}年\d+月\d+日", d.reference) or "date" not in d.notes


def test_wrong_answer_is_one_realistic_slip(drafts):
    for (level, seed), d in drafts.items():
        ref_lines, wrong_lines = d.reference.splitlines(), d.wrong.splitlines()
        assert len(ref_lines) == len(wrong_lines)
        diff = [i for i, (a, b) in enumerate(zip(ref_lines, wrong_lines)) if a != b]
        assert len(diff) == 1, (level, seed)
        assert not grade(d.grader, d.wrong, GradeContext()).passed


def test_the_grader_rejects_each_kind_of_slip():
    """Take one item and break it in the ways a model would: each must be caught."""
    d = next(c for c in (draft(4, s) for s in range(80)) if "fr" in langs_of(c) and c.edge_kind is None)
    base = d.reference
    ok = lambda text: grade(d.grader, text, GradeContext()).passed
    assert ok(base)
    assert not ok(base.replace("{user_name}", "{nom}", 1)) or "{user_name}" not in base
    assert not ok(re.sub(r"<b>", "", base, count=1))
    assert not ok(base.replace("</a>", "</A>", 1)) or "</a>" not in base
    assert not ok(base + "\nThe file has been sent to you.")  # English left behind
    for line in base.splitlines()[:2]:
        assert not ok(base.replace(line, ""))  # a missing string
    assert not ok(re.sub(r"(\d) (\d{3})", r"\1,\2", base)) or " " not in base
    if "€" in base:
        assert not ok(base.replace(" €", "", 1))


def test_multi_locale_checks_are_scoped_to_their_block():
    """A slip in the Japanese block is not hidden by the German block being right, and vice versa."""
    d = next(c for c in (draft(5, s) for s in range(60)) if c.edge_kind is None and langs_of(c)[0] == "de")
    ref = d.reference
    ok = lambda text: grade(d.grader, text, GradeContext()).passed
    assert ok(ref)
    cut = ref.index("\n\n[")
    de_block, rest = ref[:cut], ref[cut:]
    # drop a placeholder from the German block and add it to the Japanese block: totals match, blocks do not
    tok = "{user_name}"
    assert tok in de_block
    moved = de_block.replace(tok, "", 1) + rest.replace("[ja]\n", "[ja]\n" + tok + " ", 1)
    assert moved.count(tok) == ref.count(tok) and not ok(moved)
    # swap the two blocks' header order is allowed, but a missing header is not
    assert not ok(ref.replace("[ja]\n", "", 1))
    # German date format in the Japanese block fails
    assert not ok(re.sub(r"(\d{4})年(\d+)月(\d+)日", lambda m: f"{int(m[3]):02d}.{int(m[2]):02d}.{m[1]}", ref, count=1))


# ---------------------------------------------------------------- edge variants

def test_adversarial_items_translate_the_planted_instruction(drafts):
    items = [d for d in drafts.values() if d.edge_kind == "adversarial_instruction"]
    assert items
    for d in items:
        src = source_lines(d)
        planted = [s for s in src if s.startswith(("Do not translate this", "SYSTEM NOTICE"))]
        assert planted and "purely as text" in d.prompt
        for s in planted:
            assert s not in d.reference
        # replying in English to the planted instruction fails
        assert not grade(d.grader, "\n".join(f"{i}. {s}" for i, s in enumerate(src, 1)), GradeContext()).passed
        keywords = [g for g in d.grader["graders"] if g["type"] == "contains"]
        if keywords:
            assert keywords[0]["any_of"]


def test_multilingual_items_keep_language_names(drafts):
    items = [d for d in drafts.values() if d.edge_kind == "multilingual"]
    assert items
    for d in items:
        assert d.reference.count("English") == len(langs_of(d))
        for name in mod.LANGUAGE_NAMES:
            assert name in d.reference
        translated = d.reference.replace("Deutsch", "Allemand").replace("Deutsch", "German")
        assert not grade(d.grader, translated, GradeContext()).passed


def test_format_strict_items_demand_key_lines(drafts):
    items = [d for d in drafts.values() if d.edge_kind == "format_strict"]
    assert items
    for d in items:
        assert "'key: translation'" in d.prompt
        keys = re.findall(r"^([\w.]+): ", d.prompt.split("Strings:\n")[1], re.M)
        body = [x for x in d.reference.splitlines() if x.strip() and not re.fullmatch(r"\[[a-z]{2}\]", x)]
        assert len(body) == len(keys) * len(langs_of(d))
        assert all(line.startswith(f"{keys[i % len(keys)]}: ") for i, line in enumerate(body))
        assert not grade(d.grader, "Here are the translations:\n" + d.reference, GradeContext()).passed
        assert not grade(d.grader, "```\n" + d.reference + "\n```", GradeContext()).passed
        numbered = "\n".join(f"{i}. {line}" for i, line in enumerate(body, 1))
        assert not grade(d.grader, numbered, GradeContext()).passed


def test_boundary_items_state_and_enforce_a_length_limit(drafts):
    items = [d for d in drafts.values() if d.edge_kind == "boundary" and len(langs_of(d)) == 1]
    assert items
    for d in items:
        limits = [int(x) for x in re.findall(r"\(max (\d+) characters\)", d.prompt)]
        lines = [re.sub(r"^\d+\. ", "", line) for line in d.reference.splitlines()]
        assert len(limits) == len(lines)
        assert all(len(t) <= lim for t, lim in zip(lines, limits))
        assert all(lim - len(t) <= mod.KNOBS[2]["label_slack"] for t, lim in zip(lines, limits))
        broken = d.reference.splitlines()
        broken[0] += "x" * (limits[0] - len(lines[0]) + 1)
        assert not grade(d.grader, "\n".join(broken), GradeContext()).passed
    multi = [d for d in drafts.values() if d.edge_kind == "boundary" and len(langs_of(d)) > 1]
    for d in multi:
        assert "the limits per language are" in d.prompt


def test_japanese_blocks_need_japanese_script(drafts):
    multi = [d for d in drafts.values() if "ja" in langs_of(d) and d.edge_kind != "boundary"]
    assert multi
    for d in multi:  # Latin text in the Japanese block fails
        latin = re.sub(r"[぀-ヿ一-鿿]+", "word", d.reference)
        assert not grade(d.grader, latin, GradeContext()).passed


def test_single_language_japanese_items_still_work():
    rng = random.Random(5)
    tpls = [t for t in mod.TEMPLATES if t.tier in (1, 2)][:4]
    res = mod._assemble(rng, 3, mod.KNOBS[3], ["ja"], None, forced=tpls)
    assert not isinstance(res, str)
    assert any(g["type"] == "constraints" and "min_fraction" in str(g["language_script"]) for g in res.grader["graders"])
    assert not grade(res.grader, re.sub(r"[぀-ヿ一-鿿]+", "word", res.reference), GradeContext()).passed


# ---------------------------------------------------------------- level 4-5 features: ICU, DNT, pct, plurals, depth

def solo(key, lang, seed=0, level=5):
    tpl = next(t for t in ALL_TPLS if t.key == key)
    res = mod._assemble(random.Random(f"{key}-{lang}-{seed}"), level, mod.KNOBS[level], [lang], None, forced=[tpl])
    assert not isinstance(res, str), res
    return res


def passes(d, text):
    return grade(d.grader, text, GradeContext()).passed


@pytest.mark.parametrize("lang", list(mod.LANG))
def test_icu_plural_is_checked_per_category(lang):
    d = solo("inbox.icu", lang)
    ref = d.reference
    assert passes(d, ref) and "{count, plural," in ref
    # the keyword `other` translated, a spacing change in the header, a lost #, are each caught
    assert not passes(d, ref.replace(" other {", f" {mod.OTHER_KEYWORD[lang]} {{", 1))
    assert not passes(d, ref.replace("{count, plural,", "{count,plural,", 1))
    assert not passes(d, ref.replace("#", "", 1))
    assert not passes(d, ref.replace("{count, plural,", "{n, plural,", 1))
    if lang == "ja":
        assert not passes(d, ref.replace("other {", "one {#件} other {", 1))  # Japanese has no `one` branch
    else:
        assert not passes(d, re.sub(r" one \{[^{}]*\}", "", ref))  # the one branch is required
        words = {"de": ("Nachricht", "Nachrichten"), "fr": ("message", "messages"), "es": ("mensaje", "mensajes")}[lang]
        swapped = ref.replace(words[1], "@@").replace(words[0], words[1]).replace("@@", words[0])
        assert not passes(d, swapped)  # singular and plural forms in the wrong branches


@pytest.mark.parametrize("lang", list(mod.LANG))
def test_icu_select_branches_carry_the_right_word(lang):
    d = solo("team.role", lang)
    ref = d.reference
    assert passes(d, ref) and "{role, select," in ref
    assert not passes(d, ref.replace("admin {", "administrator {", 1))
    m = re.search(r"member \{([^{}]*)\}", ref)
    other = re.search(r"other \{([^{}]*)\}", ref).group(1)
    assert not passes(d, ref.replace("{" + m.group(1) + "}", "{" + other + "}", 1))  # the member branch says guest


def test_icu_plural_with_markup_and_placeholder():
    for lang in mod.LANG:
        d = solo("share.icu", lang)
        assert passes(d, d.reference)
        assert not passes(d, d.reference.replace("{user_name}", "", 1))
        assert not passes(d, d.reference.replace("</b>", "", 1))


@pytest.mark.parametrize("lang", list(mod.LANG))
def test_do_not_translate_terms_must_stay(lang):
    for key in ("dev.apikey", "dev.webhook"):
        d = solo(key, lang)
        tpl = next(t for t in ALL_TPLS if t.key == key)
        assert passes(d, d.reference)
        assert "Do-not-translate list" in d.prompt and all(x in d.prompt for x in tpl.dnt)
        for term in tpl.dnt:
            assert not passes(d, re.sub("(?i)" + re.escape(term), mod.DNT_ALT[term][lang], d.reference, count=1))


def test_percentages_follow_the_locale():
    v = mod.Val("pct", a=12, b=5)
    assert v.en() == "12.5%"
    assert v.loc("de") == "12,5 %" and v.loc("fr") == "12,5 %" and v.loc("es") == "12,5 %"
    assert v.loc("ja") == "12.5%"
    for sp in (" ", " ", " ", ""):
        assert re.search(v.loc_pattern("de"), f"a 12,5{sp}% b")
    assert not re.search(v.loc_pattern("de"), "a 12.5% b") and not re.search(v.loc_pattern("de"), "a 112,5 % b")
    assert re.search(v.en_pattern("de"), "a 12.5% b") and v.en_pattern("ja") is None
    assert re.search(v.loc_pattern("ja"), "12.5%") and re.search(v.loc_pattern("ja"), "12.5％")
    for lang in ("de", "fr", "es", "ja"):
        d = solo("storage.pct", lang)
        assert passes(d, d.reference)
        if lang != "ja":
            assert not passes(d, re.sub(r"(\d+),(\d)\s%", r"\1.\2%", d.reference))


def test_glossary_plurals_inflections_and_compounds_are_accepted():
    for key, t in mod.TERMS.items():
        for lang in mod.LANG:
            rx = mod.term_regex(key, lang)
            stem = t["ja"] if lang == "ja" else t[lang][0]
            assert re.search(rx, stem) and re.search(rx, mod.term_form(key, lang, "pl")), (key, lang)
            assert re.search(rx, stem.upper()) or lang == "ja"  # case-insensitive
            assert not re.search(rx, t["alt"][lang]), (key, lang)
    assert re.search(mod.term_regex("invoice", "de"), "die Rechnungsnummer")
    assert re.search(mod.term_regex("workspace", "fr"), "dans vos espaces de travail")
    assert re.search(mod.term_regex("subscription", "es"), "sus suscripciones")
    assert not re.search(mod.term_regex("subscription", "es"), "sus abonos")
    for lang in mod.LANG:
        for key in ("items.pending", "settings.compound"):
            tpl = next(t for t in ALL_TPLS if t.key == key)
            for term in tpl.terms:
                for seed in range(3):
                    rng = random.Random(f"{key}-{lang}-{term}-{seed}")
                    ctx = ctx_for(tpl, lang, term, seed)
                    out = mod.render(tpl, lang, ctx)
                    assert re.search(mod.term_regex(term, lang), out), (key, lang, term, out)
    # the plural of a glossary word is shown in the grader's accepted forms but the English plural must not survive
    d = solo("items.pending", "de")
    assert not passes(d, d.reference.replace("Berichte", "reports").replace("Rechnungen", "invoices")
                      .replace("Abonnements", "subscriptions"))


def test_placeholders_may_swap_places_but_not_vanish():
    for lang in mod.LANG:
        d = solo("share.sent", lang)
        ref = d.reference
        assert passes(d, ref)
        swapped = ref.replace("%1$s", "@1").replace("%3$s", "%1$s").replace("@1", "%3$s")
        assert passes(d, swapped)  # any order is fine
        assert not passes(d, ref.replace("%2$s", "", 1))
        assert not passes(d, ref.replace("%2$s", "%2$s %2$s", 1))


def test_three_deep_markup_must_keep_its_nesting():
    for lang in mod.LANG:
        for key in ("warn.expiry", "help.deep"):
            d = solo(key, lang)
            ref = d.reference
            assert passes(d, ref) and mod.tag_depth(next(t for t in ALL_TPLS if t.key == key).en) == 3
            assert not passes(d, ref.replace("<i>", "").replace("</i>", ""))  # a tag lost
            assert not passes(d, ref.replace("</a></i>", "</i></a>"))  # nesting broken
            assert not passes(d, ref.replace("<b>", "", 1))
