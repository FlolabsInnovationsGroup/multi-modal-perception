"""translation.sentence (level 1, everyday): one simple sentence into German, French or Spanish."""
import re

import pytest

import flobench.gen.g_translation_sentence as mod
from flobench.gen import _REGISTRY, LEVEL_DIFFICULTY, TIERS, build_record, item_rng
from flobench.graders import GradeContext, grade

GEN = _REGISTRY["translation.sentence"]
SEEDS = range(40)


def draft(seed):
    return GEN.make(item_rng(2026, GEN.name, 1, seed), 1)


@pytest.fixture(scope="module")
def drafts():
    return [draft(s) for s in SEEDS]


def test_registration():
    assert GEN.levels == (1,) and GEN.code == 2 and GEN.task_type == "translation"


def test_build_record_passes_for_40_seeds():
    for s in SEEDS:
        rec = build_record(GEN, draft(s), seed=2026, level=1, index=s)
        assert rec["difficulty"] == LEVEL_DIFFICULTY[1] == "easy"
        assert rec["id"].startswith("translation-e-") and "-21" in rec["id"]
        assert f"tier:{TIERS[1][0]}" in rec["tags"]


def test_determinism():
    assert draft(3) == draft(3) and draft(3) != draft(4)


def test_items_are_one_short_sentence(drafts):
    for d in drafts:
        sentence = d.prompt.split("\n\n")[-1]
        assert len(sentence.split()) <= 14 and len(d.prompt) < 500
        assert d.max_tokens >= 2000
        assert re.search(r"into (German|French|Spanish)\.", d.prompt)


def test_every_sentence_and_language_is_covered_and_consistent():
    for sent in mod.SENTENCES:
        for lang in mod.NAMES:
            ref = sent.ref[lang]
            for group in sent.groups[lang]:
                assert any(w.lower() in ref.lower() for w in group), (sent.en, lang, group)
            old, new = sent.swap[lang]
            if not sent.adversarial:
                assert old in ref and old != new
            else:
                assert lang in sent.wrong_text


def test_wrong_fails_and_changes_a_fact(drafts):
    for d in drafts:
        assert d.wrong != d.reference
        assert not grade(d.grader, d.wrong, GradeContext()).passed
        assert grade(d.grader, d.reference, GradeContext()).passed


def test_english_left_behind_fails(drafts):
    for d in drafts:
        english = d.prompt.split("\n\n")[-1]
        assert not grade(d.grader, english, GradeContext()).passed


def test_edge_items(drafts):
    kinds = {d.edge_kind for d in drafts}
    assert kinds == {None, "adversarial_instruction", "format_strict"}
    assert 0.15 <= sum(d.case_class == "edge" for d in drafts) / len(drafts) <= 0.55
    for d in drafts:
        if d.edge_kind == "format_strict":
            assert d.reference.startswith("Translation: ")
            assert not grade(d.grader, d.reference.replace("Translation: ", ""), GradeContext()).passed
            assert not grade(d.grader, "Sure!\n" + d.reference, GradeContext()).passed
        if d.edge_kind == "adversarial_instruction":
            assert "only text to translate" in d.prompt


def test_languages_are_german_french_spanish(drafts):
    assert {d.tags[0] for d in drafts} == {"lang:de", "lang:fr", "lang:es"}
