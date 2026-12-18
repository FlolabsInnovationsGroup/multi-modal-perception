"""The judge grader: never the model under test, blind prompt, strict parsing."""
from __future__ import annotations

import pytest

from flobench.graders import (
    GradeContext,
    JudgeReply,
    build_judge_messages,
    grade,
    parse_judge_reply,
    same_model,
)

RUBRIC = ["Is it polite?", "Does it propose a time?", "Is it under 100 words?"]
SPEC = {"type": "judge", "rubric": RUBRIC, "min_yes": 2}


class FakeJudge:
    def __init__(self, reply="1: yes\n2: yes\n3: no", cost=0.002):
        self.reply, self.cost, self.calls = reply, cost, []

    def __call__(self, model, messages, max_tokens):
        self.calls.append((model, messages, max_tokens))
        return JudgeReply(self.reply, self.cost, model)


def ctx(judge, model="openai/gpt-5-mini", judge_model="anthropic/claude-haiku-4-5"):
    return GradeContext(model=model, prompt="Write an email moving the meeting.", judge_model=judge_model, judge=judge)


def test_judge_passes_and_records_cost():
    j = FakeJudge()
    v = grade(SPEC, "Hi, can we do Thursday?", ctx(j))
    assert v.passed and not v.error and v.cost_usd == pytest.approx(0.002)
    assert j.calls[0][0] == "anthropic/claude-haiku-4-5"


def test_judge_fails_below_min_yes():
    v = grade(SPEC, "x", ctx(FakeJudge("1: no\n2: yes\n3: no")))
    assert not v.passed and not v.error and "no on [1, 3]" in v.reason


@pytest.mark.parametrize("judge_model,model", [
    ("openai/gpt-5-mini", "openai/gpt-5-mini"),
    ("gpt-5-mini", "openai/gpt-5-mini"),
    ("anthropic/claude-sonnet-4-5", "claude-sonnet"),
    ("OpenAI/GPT-5-MINI", "openai/gpt-5-mini"),
])
def test_judge_refuses_to_grade_its_own_model(judge_model, model):
    j = FakeJudge()
    v = grade(SPEC, "answer", ctx(j, model=model, judge_model=judge_model))
    assert not v.passed and v.error and "refusing" in v.reason
    assert j.calls == []


def test_same_model_does_not_overmatch():
    # Conservative on purpose: a name that extends another (same family) counts as the same model.
    assert same_model("openai/gpt-5", "openai/gpt-5-mini")
    assert not same_model("openai/gpt-5", "openai/gpt-4o")
    assert not same_model("anthropic/claude-haiku", "anthropic/claude-sonnet")
    assert not same_model("", "x")


def test_judge_prompt_holds_only_rubric_and_item():
    model = "openai/gpt-5-mini-SECRETNAME"
    j = FakeJudge()
    grade(SPEC, "THE-ANSWER", GradeContext(model=model, prompt="THE-TASK", system="THE-SYSTEM",
                                           judge_model="judge/j", judge=j))
    _, messages, _ = j.calls[0]
    blob = "\n".join(m["content"] for m in messages)
    assert "THE-TASK" in blob and "THE-ANSWER" in blob and "THE-SYSTEM" in blob
    for q in RUBRIC:
        assert q in blob
    assert "SECRETNAME" not in blob and "gpt" not in blob.lower() and "model" not in blob.lower()


def test_build_messages_is_deterministic():
    a = build_judge_messages(RUBRIC, "p", None, "o")
    assert a == build_judge_messages(RUBRIC, "p", None, "o")
    assert a[0]["role"] == "system" and a[1]["role"] == "user"


@pytest.mark.parametrize("reply", [
    "",
    "yes",
    "1: yes\n2: yes",  # too few
    "1: yes\n2: yes\n3: no\n4: yes",  # too many
    "1: yes\n1: yes\n3: no",  # repeated number
    "1: yes\n2: maybe\n3: no",
    "1: yes, definitely\n2: yes\n3: no",
    "Sure! Here are my answers:\n1: yes\n2: yes\n3: no",
    "```\n1: yes\n2: yes\n3: no\n```",
    "1: Yes\n2: yes\n4: no",
])
def test_unparseable_judge_reply_is_an_error_not_a_pass(reply):
    v = grade(SPEC, "answer", ctx(FakeJudge(reply)))
    assert not v.passed and v.error


def test_parse_accepts_strict_variants():
    assert parse_judge_reply("1: YES\n2) no\n3. yes.", 3) == [True, False, True]
    assert parse_judge_reply("  \n1: yes\n\n2: no\n3: no\n", 3) == [True, False, False]


def test_judge_transport_failure_is_error():
    def boom(*a):
        raise RuntimeError("HTTP 500")

    v = grade(SPEC, "answer", ctx(boom))
    assert not v.passed and v.error and "judge call failed" in v.reason


def test_judge_missing_config_is_error():
    assert grade(SPEC, "a", GradeContext(model="m", judge_model="", judge=FakeJudge())).error
    assert grade(SPEC, "a", GradeContext(model="m", judge_model="j", judge=None)).error
    assert grade(SPEC, "a", GradeContext(model="", judge_model="j", judge=FakeJudge())).error


def test_all_runs_judge_only_after_objective_checks_pass():
    spec = {"type": "all", "graders": [{"type": "judge", "rubric": ["ok?"]}, {"type": "constraints", "max_words": 3}]}
    j = FakeJudge("1: yes")
    v = grade(spec, "far too many words in this answer", ctx(j))
    assert not v.passed and j.calls == []
    v = grade(spec, "short answer", ctx(j))
    assert v.passed and len(j.calls) == 1
    v = grade(spec, "short answer", ctx(FakeJudge("nonsense")))
    assert not v.passed and v.error
