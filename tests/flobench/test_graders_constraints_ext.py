"""The `constraints` grader keys added for the writing generators:
sentences, paragraphs, paragraph_starts, max_words_per_sentence, forbidden_chars."""
import pytest

from flobench.graders import (
    GradeContext,
    check_grader_spec,
    count_sentences,
    first_word,
    grade_constraints,
    split_paragraphs,
    split_sentences,
)

CTX = GradeContext()


def run(spec: dict, text: str):
    return grade_constraints(spec, text, CTX)


# ------------------------------------------------------------------ spec checks

@pytest.mark.parametrize("spec", [
    {"type": "constraints", "sentences": 3},
    {"type": "constraints", "paragraphs": 2, "paragraph_starts": ["Hello", "Thanks"]},
    {"type": "constraints", "max_words_per_sentence": 20, "forbidden_chars": "!;"},
])
def test_spec_accepts_new_keys(spec):
    assert check_grader_spec(spec) == []


@pytest.mark.parametrize("spec", [
    {"type": "constraints", "sentences": -1},
    {"type": "constraints", "sentences": "3"},
    {"type": "constraints", "sentences": True},
    {"type": "constraints", "paragraphs": 1.5},
    {"type": "constraints", "max_words_per_sentence": "ten"},
    {"type": "constraints", "paragraph_starts": []},
    {"type": "constraints", "paragraph_starts": "Hello"},
    {"type": "constraints", "paragraph_starts": ["Hello", ""]},
    {"type": "constraints", "forbidden_chars": ""},
    {"type": "constraints", "forbidden_chars": ["!"]},
])
def test_spec_rejects_bad_values(spec):
    assert check_grader_spec(spec)


# ------------------------------------------------------------------ sentences

def test_sentences_exact():
    text = "One sentence here. Another one follows. And a third?"
    assert run({"sentences": 3}, text).passed
    assert not run({"sentences": 2}, text).passed
    assert not run({"sentences": 4}, text).passed


def test_sentences_ignores_abbreviations_and_decimals():
    text = "Use a tool, e.g. a hammer, for 3.5 hours. Then rest. Dr. Lee agrees, i.e. it is fine."
    assert count_sentences(text) == 3
    assert run({"sentences": 3}, text).passed


def test_sentences_trailing_whitespace_and_newlines():
    text = "First one. Second one.\n\n   "
    assert run({"sentences": 2}, text).passed
    assert run({"sentences": 2}, "  First one.  Second one!  \n").passed


def test_sentences_across_paragraphs():
    assert run({"sentences": 3}, "A b c.\n\nD e f. G h i.").passed


def test_split_sentences_agrees_with_count_sentences():
    samples = [
        "Plain. Text here. Ok?",
        "Use e.g. this. And etc. Then more.",
        "1. First item\n2. Second item\n",
        "**Bold start.** Then _more_ text! Done.",
        "Price is $1,249.50 per month. Cheap, right?",
        "",
        "   ",
        "No terminal punctuation",
        "Quote \"ends here.\" Next one (really.) Last.",
        "日本語です。次の文です！",
    ]
    for t in samples:
        assert len(split_sentences(t)) == count_sentences(t), t


# ------------------------------------------------------------------ paragraphs

def test_paragraphs_exact():
    text = "Para one. More.\n\nPara two.\n\nPara three?"
    assert run({"paragraphs": 3}, text).passed
    assert not run({"paragraphs": 2}, text).passed


def test_paragraphs_single_newline_is_not_a_break():
    text = "Line one.\nLine two.\n\nNext paragraph."
    assert split_paragraphs(text) == ["Line one.\nLine two.", "Next paragraph."]
    assert run({"paragraphs": 2}, text).passed


def test_paragraphs_whitespace_only_lines_and_extra_blank_lines():
    text = "\n\n  A first.  \n \t \nB second.\n\n\n\nC third.\n\n"
    assert run({"paragraphs": 3}, text).passed


def test_paragraphs_empty_text():
    assert not run({"paragraphs": 1}, "   \n ").passed


# ------------------------------------------------------------------ paragraph_starts

def test_paragraph_starts_case_insensitive_and_in_order():
    text = "hello there. Nice.\n\nTHANKS again.\n\nIf not, ok?"
    assert run({"paragraph_starts": ["Hello", "Thanks", "If"]}, text).passed
    assert not run({"paragraph_starts": ["Thanks", "Hello", "If"]}, text).passed


def test_paragraph_starts_needs_matching_count():
    text = "Hello there.\n\nThanks again."
    assert not run({"paragraph_starts": ["Hello"]}, text).passed
    assert not run({"paragraph_starts": ["Hello", "Thanks", "More"]}, text).passed


def test_paragraph_starts_skips_markdown_and_quotes():
    text = "**Hello** there.\n\n\"Thanks\" again.\n\n- If so."
    assert first_word("**Hello** there") == "hello"
    assert run({"paragraph_starts": ["Hello", "Thanks", "If"]}, text).passed


def test_paragraph_starts_is_a_whole_word_match():
    # "Thankful" must not satisfy "Thank".
    assert not run({"paragraph_starts": ["Thank"]}, "Thankful as always.").passed
    assert run({"paragraph_starts": ["Thank"]}, "Thank you all.").passed


def test_paragraph_starts_apostrophes_and_unicode():
    assert run({"paragraph_starts": ["Don't"]}, "Don’t worry about it.").passed
    assert run({"paragraph_starts": ["Über"]}, "über uns gibt es viel zu sagen.").passed


# ------------------------------------------------------------------ max_words_per_sentence

def test_max_words_per_sentence():
    text = "One two three four five. Six seven eight."
    assert run({"max_words_per_sentence": 5}, text).passed
    assert not run({"max_words_per_sentence": 4}, text).passed


def test_max_words_per_sentence_counts_like_count_words():
    # "-" and "&" tokens contain no letter or digit, so they are not words.
    assert run({"max_words_per_sentence": 3}, "One - two & three.").passed
    # An abbreviation does not split a sentence, so its words stay together.
    assert not run({"max_words_per_sentence": 5}, "Bring tools, e.g. a hammer and a saw.").passed
    assert run({"max_words_per_sentence": 8}, "Bring tools, e.g. a hammer and a saw.").passed


def test_max_words_per_sentence_decimal_does_not_split():
    assert run({"max_words_per_sentence": 6}, "It took 3.5 hours to finish.").passed
    assert not run({"max_words_per_sentence": 5}, "It took 3.5 hours to finish.").passed


def test_max_words_per_sentence_trailing_whitespace_and_empty():
    assert run({"max_words_per_sentence": 3}, "Just three words.   \n").passed
    assert run({"max_words_per_sentence": 3}, "").passed


# ------------------------------------------------------------------ forbidden_chars

def test_forbidden_chars():
    assert run({"forbidden_chars": "!"}, "Calm text. Really?").passed
    assert not run({"forbidden_chars": "!"}, "Wow! Great.").passed
    assert not run({"forbidden_chars": "—;"}, "Fine; but no.").passed
    assert not run({"forbidden_chars": "—;"}, "Fine — but no.").passed
    assert run({"forbidden_chars": "—;"}, "Fine - but no, ok: yes.").passed


def test_forbidden_chars_reports_the_character():
    v = run({"forbidden_chars": "!;"}, "a; b")
    assert not v.passed and "';'" in v.reason


# ------------------------------------------------------------------ combined

def test_combined_keys_all_must_hold():
    spec = {
        "sentences": 3, "paragraphs": 2, "paragraph_starts": ["We", "Could"],
        "max_words_per_sentence": 8, "forbidden_chars": "!", "ends_with": "?",
    }
    good = "We fixed it. It ships on 14 March.\n\nCould you check it by Friday?"
    assert run(spec, good).passed
    assert not run(spec, good.replace("Could", "Would")).passed
    assert not run(spec, good.replace("fixed it.", "fixed it!")).passed
    assert not run(spec, good.replace("ships on", "ships very soon, probably around the start of")).passed
    assert not run(spec, good + " Thanks?").passed


def test_old_keys_still_work_alongside():
    assert run({"max_words": 6, "sentences": 2}, "One two. Three four.").passed
    assert not run({"max_words": 3, "sentences": 2}, "One two. Three four.").passed


# ------------------------------------------------------------------ min_words_per_sentence

def test_min_words_per_sentence():
    text = "This one has five words. And this one too."
    assert run({"min_words_per_sentence": 4}, text).passed
    assert not run({"min_words_per_sentence": 5}, text).passed
    assert run({"min_words_per_sentence": 4, "max_words_per_sentence": 5}, text).passed
    assert not run({"min_words_per_sentence": 2}, "Yes. Okay then.").passed


def test_min_words_per_sentence_abbreviations_and_decimals():
    assert run({"min_words_per_sentence": 6}, "Bring tools, e.g. a hammer and a saw. It took 3.5 hours to finish.").passed
    assert not run({"min_words_per_sentence": 6}, "Bring tools, e.g. a hammer. It took 3.5 hours today.").passed


# ------------------------------------------------------------------ phrase_positions

POS_TEXT = "Alpha one is here. Beta two follows now.\n\nGamma sits in the middle. Delta ends it all?"


def test_phrase_in_paragraph():
    assert run({"phrase_positions": [{"phrase": "beta two", "paragraph": 1}]}, POS_TEXT).passed
    assert not run({"phrase_positions": [{"phrase": "beta two", "paragraph": 2}]}, POS_TEXT).passed
    assert not run({"phrase_positions": [{"phrase": "beta two", "paragraph": 3}]}, POS_TEXT).passed


def test_phrase_in_sentence_position():
    ok = {"phrase": "Gamma sits", "paragraph": 2, "sentence": 1}
    assert run({"phrase_positions": [ok]}, POS_TEXT).passed
    assert not run({"phrase_positions": [{**ok, "sentence": 2}]}, POS_TEXT).passed
    assert run({"phrase_positions": [{"phrase": "ends it all", "paragraph": 2, "sentence": "last"}]}, POS_TEXT).passed
    assert not run({"phrase_positions": [{"phrase": "ends it all", "paragraph": 2, "sentence": 3}]}, POS_TEXT).passed
    assert run({"phrase_positions": [{"phrase": "BETA TWO", "paragraph": 1, "sentence": 2}]}, POS_TEXT).passed


def test_several_phrase_positions_must_all_hold():
    both = [{"phrase": "alpha one", "paragraph": 1, "sentence": 1}, {"phrase": "delta", "paragraph": 2, "sentence": "last"}]
    assert run({"phrase_positions": both}, POS_TEXT).passed
    both[1]["paragraph"] = 1
    assert not run({"phrase_positions": both}, POS_TEXT).passed


# ------------------------------------------------------------------ paragraph_figures

FIG_TEXT = "We reached 48,000 teams. Prices stay.\n\nThe fee is $12 a month.\n\nOffices open on 14 March 2027."


def test_each_paragraph_has_exactly_one_figure():
    figs = ["48,000", "$12", "14 March 2027", "$99"]
    assert run({"paragraph_figures": figs}, FIG_TEXT).passed
    two = FIG_TEXT.replace("Prices stay.", "Prices stay at $12.")
    assert not run({"paragraph_figures": figs}, two).passed  # paragraph 1 has two figures
    none = FIG_TEXT.replace("$12", "twelve dollars")
    assert not run({"paragraph_figures": figs}, none).passed  # paragraph 2 has none


def test_figures_match_whole_tokens():
    assert not run({"paragraph_figures": ["2 days"]}, "It takes 12 days.").passed  # "2 days" is not in "12 days"
    assert run({"paragraph_figures": ["12 days"]}, "It takes 12 days.").passed
    assert run({"paragraph_figures": ["$30.00"]}, "We refunded $30.00 today.").passed
    assert not run({"paragraph_figures": ["$30"]}, "We refunded $305 today.").passed
    assert run({"paragraph_figures": ["Dana Okafor"]}, "Ask **Dana Okafor** please.").passed


def test_repeated_figure_in_one_paragraph_counts_once():
    assert run({"paragraph_figures": ["$12", "$15"]}, "It costs $12 now, and $12 later.").passed


# ------------------------------------------------------------------ max_word_repeats

def test_max_word_repeats():
    text = "Refund the order today. The refund arrives soon, and the team will refund twice."
    assert not run({"max_word_repeats": 2}, text).passed  # refund x3
    assert run({"max_word_repeats": 3}, text).passed
    v = run({"max_word_repeats": 2}, text)
    assert "refund" in v.reason


def test_repeat_ignore_list_and_case_and_digits():
    text = "The cat and the dog and the bird. The end."
    assert not run({"max_word_repeats": 2}, text).passed  # the x4
    assert run({"max_word_repeats": 2, "repeat_ignore": ["the", "And"]}, text).passed
    assert not run({"max_word_repeats": 1}, "Tea or TEA?").passed
    # words that contain a digit are not counted, and neither are bare numbers
    assert run({"max_word_repeats": 1}, "On 2027 and 2027 at 10am and 10am.").passed is False  # "on" ok, "and" x2
    assert run({"max_word_repeats": 1, "repeat_ignore": ["and"]}, "On 2027 and 2027 at 10am and 10am.").passed


def test_repeats_apostrophes_and_hyphens():
    assert not run({"max_word_repeats": 1}, "Don't stop. Don’t go.").passed
    assert run({"max_word_repeats": 1}, "A well-known fact.").passed
    assert not run({"max_word_repeats": 1}, "Model RW-865 and model KL-100 differ.").passed  # "model" twice


# ------------------------------------------------------------------ spec checks for the new keys

@pytest.mark.parametrize("spec", [
    {"type": "constraints", "min_words_per_sentence": 5},
    {"type": "constraints", "phrase_positions": [{"phrase": "x", "paragraph": 1}]},
    {"type": "constraints", "phrase_positions": [{"phrase": "x", "paragraph": 2, "sentence": "last"},
                                                  {"phrase": "y", "paragraph": 1, "sentence": 3}]},
    {"type": "constraints", "paragraph_figures": ["$12", "5 days"]},
    {"type": "constraints", "max_word_repeats": 2, "repeat_ignore": ["the", "a"]},
    {"type": "constraints", "max_word_repeats": 2, "repeat_ignore": []},
])
def test_new_keys_pass_the_spec_check(spec):
    assert check_grader_spec(spec) == []


@pytest.mark.parametrize("spec", [
    {"type": "constraints", "min_words_per_sentence": 0},
    {"type": "constraints", "phrase_positions": []},
    {"type": "constraints", "phrase_positions": [{"phrase": "x"}]},
    {"type": "constraints", "phrase_positions": [{"phrase": "x", "paragraph": 0}]},
    {"type": "constraints", "phrase_positions": [{"phrase": "x", "paragraph": 1, "sentence": "first"}]},
    {"type": "constraints", "phrase_positions": [{"phrase": "x", "paragraph": 1, "extra": 1}]},
    {"type": "constraints", "paragraph_figures": []},
    {"type": "constraints", "max_word_repeats": 0},
    {"type": "constraints", "repeat_ignore": ["the"]},
    {"type": "constraints", "max_word_repeats": 2, "repeat_ignore": [""]},
])
def test_bad_new_keys_are_rejected(spec):
    assert check_grader_spec(spec)
