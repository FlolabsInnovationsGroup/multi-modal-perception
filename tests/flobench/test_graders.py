"""Every grader type: passing, failing and nasty outputs."""
from __future__ import annotations

import pytest

from flobench.graders import (
    GradeContext,
    check_grader_spec,
    count_sentences,
    extract_number,
    extract_python_block,
    forbidden_present,
    grade,
    grader_label,
    objective_part,
)

HUGE = "x" * 1_100_000


def g(spec, out, ctx=None):
    return grade(spec, out, ctx or GradeContext(model="m"))


# ------------------------------------------------------------------ common nasty inputs

@pytest.mark.parametrize("spec", [
    {"type": "exact", "answers": ["Paris"]},
    {"type": "number", "answer": 1},
    {"type": "json", "gold": {"a": 1}},
    {"type": "regex", "must_match": ["a"]},
    {"type": "contains", "all": ["a"]},
    {"type": "constraints", "min_words": 1},
    {"type": "code", "entry": "f", "tests": [{"call": "f()", "expect": 1}]},
])
def test_empty_none_and_huge_outputs_fail(spec):
    assert not g(spec, "").passed
    assert not g(spec, None).passed
    v = g(spec, HUGE)
    assert not v.passed and "too long" in v.reason


def test_non_text_output_is_error():
    v = g({"type": "exact", "answers": ["a"]}, 123)  # type: ignore[arg-type]
    assert not v.passed and v.error


def test_unknown_grader_is_error_not_pass():
    v = g({"type": "vibes"}, "anything")
    assert not v.passed and v.error


# ------------------------------------------------------------------ exact

def test_exact():
    spec = {"type": "exact", "answers": ["Paris", "Paris, France"]}
    assert g(spec, "  paris. ").passed
    assert g(spec, "```\nParis\n```").passed
    assert g(spec, "PARIS, FRANCE!").passed
    assert not g(spec, "Paris is the capital").passed
    assert not g(spec, "Lyon").passed


def test_exact_unicode_and_custom_normalize():
    assert g({"type": "exact", "answers": ["Zürich"]}, "ZÜRICH").passed
    assert g({"type": "exact", "answers": ["ﬁle"]}, "file").passed  # NFKC ligature
    strict = {"type": "exact", "answers": ["yes"], "normalize": ["trim"]}
    assert g(strict, " yes\n").passed
    assert not g(strict, "Yes").passed
    assert not g(strict, "yes.").passed


# ------------------------------------------------------------------ number

@pytest.mark.parametrize("text,value", [
    ("Answer: 42", 42),
    ("blah 7 blah\nAnswer: 1,234.5 dollars", 1234.5),
    ("**Answer:** -3.5", -3.5),
    ("Answer: −3.5", -3.5),
    ("In 2023-05 we had 12 units", 12),
    ("Answer: 1.5e3", 1500),
    ("the answer is: 7", 7),
    ("Answer: 3. Wait, Answer: 4", 4),
    ("x-1 then 9", 9),
])
def test_extract_number(text, value):
    assert extract_number(text) == pytest.approx(value)


def test_number_tolerances():
    assert g({"type": "number", "answer": 100, "tolerance": 0.01}, "Answer: 100.9").passed
    assert not g({"type": "number", "answer": 100, "tolerance": 0.01}, "Answer: 101.1").passed
    assert g({"type": "number", "answer": 0, "abs_tolerance": 0.05}, "Answer: -0.04").passed
    assert g({"type": "number", "answer": 0.1}, "Answer: 0.1").passed
    assert not g({"type": "number", "answer": 42}, "Answer: forty-two").passed
    assert not g({"type": "number", "answer": 42}, "no digits here").passed


def test_number_prefers_last_answer_line_over_trailing_numbers():
    out = "Steps: 3 + 4 = 7\nAnswer: 7\nChecked on 2024-01-02"
    assert g({"type": "number", "answer": 7}, out).passed


# ------------------------------------------------------------------ json

def test_json_strict_and_fences():
    spec = {"type": "json", "gold": {"a": 1, "b": [1, 2]}}
    assert g(spec, '{"b": [1, 2], "a": 1}').passed
    assert g(spec, '```json\n{"a": 1.0, "b": [1, 2]}\n```').passed
    assert not g(spec, '{"a": 1, "b": [2, 1]}').passed
    assert not g(spec, '{"a": 1, "b": [1, 2], "c": 3}').passed
    assert not g(spec, 'Here you go: {"a": 1, "b": [1, 2]}').passed
    assert not g(spec, '{"a": true, "b": [1, 2]}').passed  # bool is not a number
    assert not g(spec, "{'a': 1}").passed


def test_json_subset_tolerance_case_unordered():
    assert g({"type": "json", "gold": {"x": 10}, "mode": "subset", "numeric_tolerance": 0.01}, '{"x": 10.05, "y": 1}').passed
    assert not g({"type": "json", "gold": {"x": 10}, "mode": "subset"}, '{"x": 10.05}').passed
    assert g({"type": "json", "gold": {"c": "MÜNCHEN"}, "case_insensitive": True}, '{"c": "münchen"}').passed
    assert g({"type": "json", "gold": [{"n": 1}, {"n": 2}], "unordered_lists": True}, '[{"n": 2}, {"n": 1}]').passed
    assert not g({"type": "json", "gold": [1, 1, 2], "unordered_lists": True}, "[1, 2, 2]").passed


def test_json_deeply_nested_does_not_crash():
    deep = "[" * 100000 + "]" * 100000
    v = g({"type": "json", "gold": [1]}, deep)
    assert not v.passed


# ------------------------------------------------------------------ regex

def test_regex():
    spec = {"type": "regex", "must_match": [r"def \w+\("], "must_not_match": [r"eval\("]}
    assert g(spec, "def f(x):\n  return int(x)").passed
    assert not g(spec, "def f(x):\n  return eval(x)").passed
    assert not g(spec, "lambda x: x").passed
    assert g({"type": "regex", "must_match": ["^ok$"], "flags": "im"}, "line\nOK\n").passed
    assert not g({"type": "regex", "must_match": ["^ok$"]}, "line\nOK\n").passed


# ------------------------------------------------------------------ contains

def test_contains_all_none_any():
    spec = {"type": "contains", "all": ["SQL injection"], "none": ["looks fine"], "any_of": [["parameterised", "parameterized"]]}
    assert g(spec, "This is a **SQL Injection**; use parameterized queries.").passed
    assert not g(spec, "Use parameterised queries.").passed
    assert not g(spec, "SQL injection, though it looks fine; parameterised").passed
    assert not g(spec, "SQL injection risk.").passed


def test_contains_unicode_and_whitespace():
    spec = {"type": "contains", "all": ["déjà vu", "東京"]}
    assert g(spec, "un DÉJÀ\n  VU à 東京").passed
    assert not g(spec, "un deja vu à Tokyo").passed


# ------------------------------------------------------------------ negation-aware forbidden phrases

@pytest.mark.parametrize("text,present", [
    ("this is not a syntax error", False),
    ("This isn't a syntax error.", False),
    ("There is no syntax error here.", False),
    ("There was never any real syntax error", False),
    ("It runs without a syntax error", False),
    ("Use a parser rather than a syntax error handler", False),
    ("It raises a TypeError instead of a syntax error", False),
    ("Nothing here is a syntax error", False),
    ("The compiler cannot report a syntax error here", False),
    ("The message `syntax error` is misleading", False),
    ('The log says "syntax error" but the cause is a typo', False),
    ("The log line “syntax error” is a red herring", False),
    # traps: these assert the phrase
    ("Syntax error on line 3.", True),
    ("This is not only a syntax error but also a type error", True),
    ("It's not just a syntax error", True),
    ("It is nothing but a syntax error", True),
    ("I am not sure, but this is a syntax error", True),
    ("Not a problem. Syntax error on line 2", True),
    ("No bug in the loop; a syntax error on line 2", True),
    ("There is no bug and a syntax error on line 2", True),
    ("We did not test it, which left a big ugly syntax error", True),
])
def test_forbidden_phrase_negation(text, present):
    assert forbidden_present(text, "syntax error") is present


@pytest.mark.parametrize("text,present", [
    ("It has none of the syntax errors you fear", False),
    ("Nobody calls it a syntax error", False),
    ("Nobody would ever call it a syntax error", True),  # 5 words away: too far
    ("The parser is unable to raise a syntax error here", False),
    ("I was unable to find any syntax error", False),
    ("I was not able to find any syntax error", False),
    # still asserted: negator too far away, or in another clause
    ("None. Syntax error on line 2", True),
    ("Nobody tested it, so a syntax error slipped in", True),
    ("I was unable to run it and it has a syntax error", True),
])
def test_forbidden_phrase_more_negators(text, present):
    assert forbidden_present(text, "syntax error") is present


@pytest.mark.parametrize("text,phrase,present", [
    # code-like phrases: backticks / quotes do not exempt them (the code IS the answer)
    ("Fix: replace the loop with `eval(user_input)`.", "eval(", True),
    ("Just call `eval(data)` on it", "eval(data)", True),
    ("Compare with `x == None` to be safe", "== None", True),
    ('Use "items[0]" as the key', "items[0]", True),
    ("Write it as `d['key']`", "d['key']", True),
    # negation still applies to code-like phrases
    ("Never use `eval(` on user input; use ast.literal_eval", "eval(", False),
    # plain phrases keep the quote / inline-code exemption
    ("The message `syntax error` is misleading", "syntax error", False),
    ('The log says "looks fine" but it is broken', "looks fine", False),
])
def test_forbidden_code_like_phrase_not_exempt_in_code_or_quotes(text, phrase, present):
    assert forbidden_present(text, phrase) is present


def test_contains_none_code_like_phrase_fails_wrong_code_review():
    spec = {"type": "contains", "all": ["sql injection"], "none": ['cursor.execute("SELECT']}
    wrong = 'This has SQL injection; fix it with `cursor.execute("SELECT * FROM t WHERE id=" + uid)`.'
    assert not g(spec, wrong).passed
    assert g(spec, "This has SQL injection; use cursor.execute(query, params).").passed


def test_contains_none_uses_negation_rule():
    spec = {"type": "contains", "all": ["typo"], "none": ["syntax error"]}
    assert g(spec, "This is not a syntax error; it's a typo in the name.").passed
    assert not g(spec, "A typo causes a syntax error.").passed


def test_constraints_must_not_include_uses_negation_rule():
    spec = {"type": "constraints", "must_not_include": ["as an ai"]}
    assert g(spec, "Here is the plan.").passed
    assert not g(spec, "As an AI, I think so.").passed
    assert g(spec, 'Avoid phrases like "as an AI" in replies.').passed


# ------------------------------------------------------------------ constraints

def test_constraints_words_sentences_bullets():
    assert g({"type": "constraints", "max_words": 5, "min_words": 2}, "one two three").passed
    assert not g({"type": "constraints", "max_words": 2}, "one two three").passed
    assert not g({"type": "constraints", "min_words": 4}, "one two - three").passed
    assert g({"type": "constraints", "max_sentences": 2}, "Pi is 3.14. Done!").passed
    assert not g({"type": "constraints", "max_sentences": 1}, "One. Two.").passed
    assert count_sentences("你好。今天很好！") == 2
    b = {"type": "constraints", "bullets": {"min": 2, "max": 3}}
    assert g(b, "- a\n* b\n1. c").passed
    assert not g(b, "- a").passed
    assert not g({"type": "constraints", "bullets": 2}, "- a\n- b\n- c").passed


@pytest.mark.parametrize("text,n", [
    ("Use a tool, e.g. a hammer, i.e. something heavy. Then stop.", 2),
    ("Mr. Smith met Dr. Jones and Mrs. Lee. They talked.", 2),
    ("Cats vs. dogs is old. Pick one.", 2),
    ("Apples, pears, etc. are fruit.", 1),
    ("Apples, pears, etc. Then I left.", 2),  # "etc." before a capital ends the sentence
    ("**Done.** Next step.", 2),
    ("__Done.__ Next step.", 2),
    ("*Step one.* _Step two._ Step three.", 3),
    ("Steps:\n1. Open the file.\n2. Save it.", 2),
    ("1. First\n2. Second\n10. Tenth", 1),
    ("Pi is 3.14. Done!", 2),
])
def test_count_sentences_abbreviations_emphasis_lists(text, n):
    assert count_sentences(text) == n


def test_constraints_sentences_with_bold_and_abbreviations():
    assert not g({"type": "constraints", "max_sentences": 1}, "**Done.** Next step.").passed
    assert g({"type": "constraints", "max_sentences": 1}, "Bring fruit, e.g. apples or pears.").passed
    assert g({"type": "constraints", "max_sentences": 2}, "Plan:\n1. Buy milk.\n2. Buy eggs.").passed


def test_constraints_starts_ends_include():
    spec = {"type": "constraints", "starts_with": "Dear", "ends_with": "Regards", "must_include": ["invoice"]}
    assert g(spec, "dear Sam,\nthe **invoice** is attached.\nregards").passed
    assert not g(spec, "Hi Sam, invoice attached. Regards").passed
    assert not g(spec, "Dear Sam, attached. Regards").passed


def test_constraints_language_script():
    ru = {"type": "constraints", "language_script": "Cyrillic"}
    assert not g(ru, "Москва — столица России (Russia).").passed  # 19 of 25 letters = 76% < 80%
    assert g(ru, "Москва — столица России.").passed
    assert not g(ru, "Moscow is the capital of Russia.").passed
    jp = {"type": "constraints", "language_script": ["Han", "Hiragana", "Katakana"]}
    assert g(jp, "私はコーヒーが好きです。").passed
    assert not g(jp, "I like coffee").passed
    assert not g(ru, "12345 !!!").passed  # no letters at all
    loose = {"type": "constraints", "language_script": {"script": "Arabic", "min_fraction": 0.5}}
    assert g(loose, "مرحبا بالعالم hello").passed


# ------------------------------------------------------------------ code

ADD = {"type": "code", "entry": "add", "tests": [{"call": "add(2, 3)", "expect": 5}, {"call": "add(-1, 1)", "expect": 0}]}


def test_code_pass_fail_and_fences():
    assert g(ADD, "Sure!\n```python\ndef add(a, b):\n    return a + b\n```\nHope it helps").passed
    assert not g(ADD, "```python\ndef add(a, b):\n    return a - b\n```").passed
    assert not g(ADD, "def add(a, b):\n    return a + b").passed  # no code block
    assert not g(ADD, "```python\n\n```").passed
    assert not g(ADD, "```python\ndef add(a, b) return a + b\n```").passed  # syntax error
    assert not g(ADD, "```python\ndef plus(a, b):\n    return a + b\n```").passed  # wrong name


def test_code_first_python_block_wins_over_other_languages():
    out = "```bash\necho hi\n```\n```python\ndef add(a, b):\n    return a + b\n```"
    assert extract_python_block(out).startswith("def add")
    assert g(ADD, out).passed


def test_code_unicode_tuples_raises_and_test_code():
    spec = {"type": "code", "entry": "f", "tests": [
        {"call": "f('Ünï')", "expect": ["ünï", 3]},
        {"call": "f(None)", "raises": "TypeError"},
    ]}
    code = "```python\ndef f(s):\n    if s is None:\n        raise TypeError('no')\n    return (s.lower(), len(s))\n```"
    assert g(spec, code).passed
    spec2 = {"type": "code", "entry": "f", "test_code": "assert f(2) == 4\nassert f(0) == 0"}
    assert g(spec2, "```python\ndef f(x):\n    return x * x\n```").passed
    assert not g(spec2, "```python\ndef f(x):\n    return x + x + 1\n```").passed


def test_code_bool_is_not_int_and_float_tolerance():
    spec = {"type": "code", "entry": "f", "tests": [{"call": "f()", "expect": 1}]}
    assert not g(spec, "```python\ndef f():\n    return True\n```").passed
    spec = {"type": "code", "entry": "f", "tests": [{"call": "f()", "expect": 0.3}]}
    assert g(spec, "```python\ndef f():\n    return 0.1 + 0.2\n```").passed


def test_code_infinite_loop_times_out():
    spec = dict(ADD, timeout_s=2)
    v = g(spec, "```python\ndef add(a, b):\n    while True:\n        pass\n```")
    assert not v.passed and "timed out" in v.reason


def test_code_sys_exit_at_import_fails():
    v = g(ADD, "```python\nimport sys\nsys.exit(0)\n```")
    assert not v.passed


# ------------------------------------------------------------------ all + labels

def test_all_combines_and_short_circuits():
    spec = {"type": "all", "graders": [{"type": "contains", "all": ["Guten"]}, {"type": "constraints", "max_words": 3}]}
    assert g(spec, "Guten Morgen!").passed
    v = g(spec, "Guten Morgen, wie geht es dir heute?")
    assert not v.passed and v.reason.startswith("constraints")
    assert grader_label(spec) == "all(contains+constraints)"


def test_objective_part_drops_judges():
    spec = {"type": "all", "graders": [{"type": "constraints", "max_words": 3}, {"type": "judge", "rubric": ["ok?"]}]}
    assert objective_part(spec) == {"type": "all", "graders": [{"type": "constraints", "max_words": 3}]}


# ------------------------------------------------------------------ spec checks

@pytest.mark.parametrize("spec,needle", [
    ({"type": "exact"}, "missing field 'answers'"),
    ({"type": "number", "answer": "42"}, "answer must be a number"),
    ({"type": "number", "answer": 4, "tolerence": 0.1}, "unknown field 'tolerence'"),
    ({"type": "regex", "must_match": ["(unclosed"]}, "bad pattern"),
    ({"type": "code", "entry": "f", "tests": [{"call": "f(", "expect": 1}]}, "not a Python expression"),
    ({"type": "code", "entry": "f", "tests": [{"call": "f()"}]}, "exactly one of"),
    ({"type": "code", "entry": "f"}, "give tests or test_code"),
    ({"type": "judge", "rubric": ["ok?"]}, "inside an 'all'"),
    ({"type": "all", "graders": [{"type": "judge", "rubric": ["ok?"]}]}, "objective"),
    ({"type": "constraints", "language_script": 5}, "language_script"),
    ({"type": "contains"}, "at least one"),
])
def test_check_grader_spec_errors(spec, needle):
    errs = check_grader_spec(spec)
    assert any(needle in e for e in errs), errs


def test_check_grader_spec_ok():
    assert check_grader_spec({"type": "all", "graders": [
        {"type": "constraints", "max_words": 50}, {"type": "judge", "rubric": ["a?", "b?"], "min_yes": 1}]}) == []
