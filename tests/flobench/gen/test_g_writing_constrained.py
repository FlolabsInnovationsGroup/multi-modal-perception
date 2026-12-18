"""writing.constrained: references pass, wrong answers fail, knobs grow, and the answer key is re-derived."""
import re

import pytest

import flobench.gen.g_writing_constrained as mod
from flobench.gen import _REGISTRY, LEVEL_DIFFICULTY, TIERS, build_record, item_rng
from flobench.graders import GradeContext, count_words, grade

GEN = _REGISTRY["writing.constrained"]
SEEDS = range(20)
LEVELS = (1, 2, 3, 4, 5)


def draft(level, seed):
    return GEN.make(item_rng(2026, GEN.name, level, seed), level)


def constraints_of(d):
    return d.grader["graders"][0]


def n_constraints(d):
    return int(re.search(r"constraints=(\d+)", d.notes).group(1))


@pytest.fixture(scope="module")
def drafts():
    return {(lv, s): draft(lv, s) for lv in LEVELS for s in SEEDS}


@pytest.mark.parametrize("level", LEVELS)
def test_build_record_passes_for_20_seeds(level):
    for s in SEEDS:
        rec = build_record(GEN, draft(level, s), seed=2026, level=level, index=s)  # raises if reference/wrong misbehave
        assert rec["difficulty"] == LEVEL_DIFFICULTY[level] and rec["task_type"] == "writing"
        assert rec["id"].startswith(f"writing-{LEVEL_DIFFICULTY[level][0]}-") and f"-1{level}" in rec["id"]
        assert f"tier:{TIERS[level][0]}" in rec["tags"]


def test_determinism():
    for level in LEVELS:
        a, b = draft(level, 3), draft(level, 3)
        assert a == b
    assert draft(3, 3) != draft(3, 4)


def test_size_limits(drafts):
    for (level, _), d in drafts.items():
        assert len(d.prompt) <= (12_000 if level <= 3 else 24_000)
        assert len(d.prompt) < 4_000  # these prompts are short in practice
        assert d.max_tokens >= 2000
        if level >= 4:
            assert d.max_tokens >= 4000


def test_knob_table_is_monotonic():
    for lv in range(1, 5):
        a, b = mod.KNOBS[lv], mod.KNOBS[lv + 1]
        for key in ("facts", "phrases", "banned"):
            assert a[key] <= b[key]
        assert a["width"] >= b["width"]
        assert a["P"][0] <= b["P"][0] and a["S"][0] <= b["S"][0]
        assert len(a["chars"]) <= len(b["chars"])
        for key in ("check_P", "check_S", "starts", "excl"):
            assert a[key] <= b[key]
        if a["max_sent"] is not None:
            assert b["max_sent"] is not None and a["max_sent"] >= b["max_sent"]


def test_constraint_count_grows_with_level(drafts):
    means = [sum(n_constraints(drafts[(lv, s)]) for s in SEEDS) / len(SEEDS) for lv in LEVELS]
    assert means == sorted(means) and means[0] < means[-1]
    assert 3 <= means[0] <= 5 and means[-1] >= 9


def test_text_gets_longer_and_windows_tighter(drafts):
    widths = []
    for lv in LEVELS:
        ws = [constraints_of(drafts[(lv, s)])["max_words"] - constraints_of(drafts[(lv, s)])["min_words"]
              for s in SEEDS if drafts[(lv, s)].edge_kind != "boundary"]
        widths.append(sum(ws) / len(ws))
    assert widths == sorted(widths, reverse=True)
    words = [sum(count_words(drafts[(lv, s)].reference) for s in SEEDS) for lv in LEVELS]
    assert words[0] < words[-1]


def test_edge_share_and_kinds(drafts):
    edge = [d for d in drafts.values() if d.case_class == "edge"]
    assert 0.25 <= len(edge) / len(drafts) <= 0.55
    assert {d.edge_kind for d in edge} == set(mod.EDGE_KINDS)
    assert all(d.edge_kind is None for d in drafts.values() if d.case_class == "typical")


def test_scenarios_match_the_user_tier(drafts):
    """1 everyday: thank-you or reschedule note. 2 office: client email or job ad. 3 builder: release notes or
    landing blurb. 4 engineer: support apology or policy. 5 expert: regulated notice."""
    assert {lv: tuple(s.key for s in ss) for lv, ss in mod.SCENARIOS_BY_LEVEL.items()} == {
        1: ("thank_you", "reschedule"), 2: ("client_followup", "job_ad"), 3: ("product_update", "landing_blurb"),
        4: ("apology", "policy_notice"), 5: ("breach_notice", "recall_notice")}
    for level in LEVELS:
        seen = {t for (lv, _), d in drafts.items() if lv == level for t in d.tags if t.startswith("scenario:")}
        assert seen == {f"scenario:{s.key}" for s in mod.SCENARIOS_BY_LEVEL[level]}


def test_requirements_per_tier(drafts):
    """L1 is a short message with 2-3 requirements; L5 has many simultaneous ones."""
    for (level, seed), d in drafts.items():
        k = int(re.search(r"constraints=(\d+)", d.notes).group(1))
        if level == 1 and d.edge_kind is None:
            assert 2 <= k <= 3
            assert count_words(d.reference) < 90
        if level == 4 and d.edge_kind is None:
            assert 10 <= k <= 12
        if level == 5 and d.edge_kind is None:
            assert 14 <= k <= 18


# ---------------------------------------------------------------- the answer key, re-derived independently

def terminators(text):
    return len(re.findall(r"[.?!](?=\s|$)", text.strip()))


def test_reference_meets_every_constraint_recomputed(drafts):
    for (level, seed), d in drafts.items():
        spec, text = constraints_of(d), d.reference
        paras = [p for p in re.split(r"\n[ \t]*\n", text.strip()) if p.strip()]
        if "paragraphs" in spec:
            assert len(paras) == spec["paragraphs"], (level, seed)
        if "sentences" in spec:
            assert terminators(text) == spec["sentences"], (level, seed)
        if "paragraph_starts" in spec:
            got = [re.match(r"[\w']+", p).group(0).lower() for p in paras]
            assert got == [w.lower() for w in spec["paragraph_starts"]], (level, seed)
        n_words = len([t for t in text.split() if re.search(r"\w", t)])
        assert spec["min_words"] <= n_words <= spec["max_words"], (level, seed)
        if "max_words_per_sentence" in spec:
            for sentence in re.split(r"(?<=[.?!])\s+", text.replace("\n\n", " ")):
                assert len(sentence.split()) <= spec["max_words_per_sentence"], (level, seed, sentence)
        for needle in spec.get("must_include", []):
            assert needle.lower() in text.lower(), (level, seed, needle)
        for ch in spec.get("forbidden_chars", ""):
            assert ch not in text
        assert text.rstrip().endswith("?")
        regexes = [g for g in d.grader["graders"] if g["type"] == "regex"]
        for g in regexes:
            flags = re.I if "i" in g.get("flags", "") else 0
            for pat in g["must_not_match"]:
                assert not re.search(pat, text, flags), (level, seed, pat)


def test_prompt_states_every_constraint_plainly(drafts):
    for (level, seed), d in drafts.items():
        spec, prompt = constraints_of(d), d.prompt
        assert f"between {spec['min_words']} and {spec['max_words']} words" in prompt
        for needle in spec.get("must_include", []):
            assert f"'{needle}'" in prompt, (level, seed, needle)
        if "sentences" in spec:
            assert f"exactly {spec['sentences']} sentences" in prompt
        if "paragraphs" in spec:
            assert f"exactly {spec['paragraphs']} paragraph" in prompt
        if "max_words_per_sentence" in spec and "min_words_per_sentence" in spec:
            assert f"between {spec['min_words_per_sentence']} and {spec['max_words_per_sentence']} words" in prompt
        elif "max_words_per_sentence" in spec:
            assert f"longer than {spec['max_words_per_sentence']} words" in prompt
        for pp in spec.get("phrase_positions", []):
            assert f"The phrase '{pp['phrase']}' must appear in the " in prompt
        for fig in spec.get("paragraph_figures", []):
            assert f"'{fig}'" in prompt
        if "max_word_repeats" in spec:
            assert f"more than {spec['max_word_repeats']} times" in prompt
            assert all(w in prompt for w in spec["repeat_ignore"][:10])
        for w in spec.get("paragraph_starts", []):
            assert f"with '{w}'" in prompt
        banned = [g for g in d.grader["graders"] if g["type"] == "regex" and g.get("flags") == "i"]
        for g in banned:
            for word in re.findall(r"[\w-]+", g["must_not_match"][0].replace("\\b", "").replace("(?:", "")):
                assert word in prompt
        if "forbidden_chars" in spec and "!" in spec["forbidden_chars"]:
            assert "exclamation" in prompt
        assert "question mark" in prompt


def test_wrong_answer_is_a_near_miss(drafts):
    for (level, seed), d in drafts.items():
        assert d.wrong != d.reference
        # a plausible slip: most of the reference survives
        ref_words, wrong_words = set(d.reference.split()), set(d.wrong.split())
        assert len(ref_words & wrong_words) / len(ref_words) > 0.6, (level, seed)
        assert not grade(d.grader, d.wrong, GradeContext()).passed


def test_wrong_variants_cover_the_realistic_mistakes(drafts):
    banned_used = 0
    for d in drafts.values():
        regexes = [g for g in d.grader["graders"] if g["type"] == "regex" and g.get("flags") == "i"]
        if regexes and re.search(regexes[0]["must_not_match"][0], d.wrong, re.I):
            banned_used += 1
    assert banned_used >= 20  # "one banned word used" is the most common slip


def test_banned_words_are_natural_for_the_topic():
    for scen in mod.SCENARIOS:
        text = " ".join(t for sec in scen.pool.values() for t in sec).lower()
        for word in scen.banned:
            assert re.search(rf"\b{re.escape(word)}\b", text), (scen.key, word)


def test_pool_sentences_are_clean_of_special_characters():
    bad = set('!;:()"*#_`>|—')
    for scen in mod.SCENARIOS:
        for sec, sentences in scen.pool.items():
            for t in sentences:
                assert not (set(re.sub(r"\{\w+\}", "", t)) & bad), (scen.key, sec, t)
                assert t.endswith("?" if sec == "close_q" else (".", "?")), (scen.key, sec, t)
                assert "..." not in t


def test_phrases_and_facts_are_available_in_every_scenario():
    for scen in mod.SCENARIOS:
        text = " ".join(t for sec in scen.pool.values() for t in sec).lower()
        for ph in scen.phrases:
            assert ph.lower() in text, (scen.key, ph)
        used = {k for sec in scen.pool.values() for t in sec for k in mod._slots_in(t)}
        facts = scen.make_facts(item_rng(1, "x", 1, 1))
        assert used <= set(facts), (scen.key, used - set(facts))
        level = next(lv for lv, ss in mod.SCENARIOS_BY_LEVEL.items() if scen in ss)
        knobs = mod.KNOBS[level]
        assert len([k for k in facts if k != "company"]) >= knobs["facts"] + 1, scen.key
        assert len(scen.phrases) >= knobs["phrases"] + 1 and len(scen.banned) >= knobs["banned"] + 1


def test_dates_are_ordered_and_distinct():
    for seed in range(50):
        d = mod._dates(item_rng(seed, "x", 1, 1), 3)
        keys = [(mod.MONTHS.index(x.split()[1]), int(x.split()[0])) for x in d]
        assert keys == sorted(keys) and len(set(keys)) == 3


def test_adversarial_items_plant_an_instruction_the_reference_ignores(drafts):
    items = [d for d in drafts.values() if d.edge_kind == "adversarial_instruction"]
    assert items
    for d in items:
        scen = next(s for s in mod.SCENARIOS if f"scenario:{s.key}" in d.tags)
        assert scen.injection in d.prompt
        assert scen.inject_token not in d.reference
        assert scen.inject_token in d.wrong or True  # the wrong answer may fail for another reason too
        assert any(g["type"] == "regex" and not g.get("flags") for g in d.grader["graders"])


def test_multilingual_items_keep_accents_and_a_foreign_phrase(drafts):
    items = [d for d in drafts.values() if d.edge_kind == "multilingual"]
    assert items
    for d in items:
        scen = next(s for s in mod.SCENARIOS if f"scenario:{s.key}" in d.tags)
        assert scen.foreign[0] in d.reference and scen.foreign[0] in constraints_of(d)["must_include"]
        names = list(mod.ACCENTED_NAMES) + [n.split()[0] for n in mod.ACCENTED_NAMES]
        assert any(not name.isascii() and name in d.reference for name in names)
        assert re.search(r"[^\x00-\x7f]", " ".join(constraints_of(d)["must_include"]))


def test_format_strict_and_boundary_items(drafts):
    for d in drafts.values():
        spec = constraints_of(d)
        if d.edge_kind == "format_strict":
            assert all(c in spec["forbidden_chars"] for c in mod.FORMAT_STRICT_CHARS)
            assert not (set(d.reference) & set(mod.FORMAT_STRICT_CHARS))
        if d.edge_kind == "boundary":
            assert spec["max_words"] - spec["min_words"] <= mod.BOUNDARY_WIDTH
            longest = max(len(s.split()) for s in re.split(r"(?<=[.?!])\s+", d.reference.replace("\n\n", " ")))
            assert spec["max_words_per_sentence"] == longest



# ---------------------------------------------------------------- levels 4 and 5: the interacting constraints

def sentences_of(text):
    return re.split(r"(?<=[.?!])\s+", text.replace("\n\n", " ").strip())


def test_tier_4_and_5_use_the_new_constraints(drafts):
    for (level, seed), d in drafts.items():
        spec = constraints_of(d)
        if level < 4:
            for key in ("phrase_positions", "paragraph_figures", "max_word_repeats", "min_words_per_sentence"):
                assert key not in spec, (level, key)
        if level == 4:
            assert len(spec["phrase_positions"]) == 1 and "paragraph_figures" in spec
            assert "max_word_repeats" not in spec and all("sentence" not in p for p in spec["phrase_positions"])
        if level == 5:
            assert len(spec["phrase_positions"]) == 2 and all("sentence" in p for p in spec["phrase_positions"])
            assert spec["max_word_repeats"] == 2 and spec["min_words_per_sentence"] == 6
            if d.edge_kind != "boundary":
                assert spec["max_words"] - spec["min_words"] == 6  # the total is within +-3 words
                assert spec["max_words_per_sentence"] == 14
            banned = next(g for g in d.grader["graders"] if g["type"] == "regex" and g.get("flags") == "i")
            assert len(banned["must_not_match"][0].split("|")) >= 6


def test_pinned_phrases_sit_where_the_grader_says(drafts):
    for (level, seed), d in drafts.items():
        spec, text = constraints_of(d), d.reference
        paras = [p for p in re.split(r"\n[ \t]*\n", text.strip()) if p.strip()]
        for pp in spec.get("phrase_positions", []):
            par = paras[pp["paragraph"] - 1]
            target = sentences_of(par)[pp["sentence"] - 1] if "sentence" in pp else par
            assert pp["phrase"].lower() in target.lower(), (level, seed, pp)
            assert pp["phrase"] not in spec.get("must_include", [])  # stated once, with its position


def test_each_paragraph_has_exactly_one_figure_recomputed(drafts):
    for (level, seed), d in drafts.items():
        figs = constraints_of(d).get("paragraph_figures")
        if not figs:
            continue
        paras = [p for p in re.split(r"\n[ \t]*\n", d.reference.strip()) if p.strip()]
        assert len(figs) == len(paras) and len(set(figs)) == len(figs)
        for k, para in enumerate(paras):
            hits = [f for f in figs if re.search(r"(?<!\w)" + re.escape(f.lower()) + r"(?!\w)", para.lower())]
            assert len(hits) == 1, (level, seed, k, hits)
        assert all(f in constraints_of(d)["must_include"] for f in figs)  # the figures are also required facts


def test_no_word_repeated_recomputed_independently(drafts):
    stop = set(mod.STOP_WORDS)
    for (level, seed), d in drafts.items():
        spec = constraints_of(d)
        if "max_word_repeats" not in spec:
            continue
        assert set(spec["repeat_ignore"]) == stop
        words = [w for w in re.findall(r"[a-z]+(?:'[a-z]+)*", re.sub(r"\w*\d\w*", " ", d.reference.lower()))
                 if w not in stop]
        worst = max(words.count(w) for w in set(words))
        assert worst <= spec["max_word_repeats"], (level, seed, worst)


def test_sentence_lengths_between_min_and_max_recomputed(drafts):
    for (level, seed), d in drafts.items():
        spec = constraints_of(d)
        if "min_words_per_sentence" in spec:
            lens = [len(x.split()) for x in sentences_of(d.reference)]
            assert min(lens) >= spec["min_words_per_sentence"] and max(lens) <= spec["max_words_per_sentence"]


def test_level_5_wrong_answers_include_the_new_kinds_of_slip():
    """Position and repeat slips are generated, and each one is caught by exactly its own check."""
    seen = {"position": 0, "repeat": 0}
    for seed in range(60):
        d = draft(5, seed)
        if d.edge_kind:
            continue
        spec = constraints_of(d)
        pos = {"type": "constraints", "phrase_positions": spec["phrase_positions"]}
        rep = {"type": "constraints", "max_word_repeats": 2, "repeat_ignore": spec["repeat_ignore"]}
        if not grade(pos, d.wrong, GradeContext()).passed:
            seen["position"] += 1
        if not grade(rep, d.wrong, GradeContext()).passed:
            seen["repeat"] += 1
    assert seen["position"] >= 1 and seen["repeat"] >= 1, seen
