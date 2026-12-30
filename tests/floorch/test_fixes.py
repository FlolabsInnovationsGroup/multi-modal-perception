"""The three fixes from the first benchmark: full spec for every agent, cut-off answers
retried with a bigger budget, and the integrator running the tests (with one repair round)."""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from floorch.client import CallResult  # noqa: E402
from floorch.executor import cut_off, run_plan  # noqa: E402
from floorch.plan import validate_plan  # noqa: E402
from floorch.pool import ContextPool  # noqa: E402
from floorch.verify import describe, main_block, run_check, modules_under_test, verify_and_repair  # noqa: E402

GOOD = "def add(a, b):\n    return a + b\n"
BAD = "def add(a, b):\n    return a - b\n"
TESTS = "from calc import add\n\ndef test_add():\n    assert add(2, 3) == 5\n"


def fence(code: str) -> str:
    return f"```python\n{code}```"


class ScriptedRouter:
    """Returns the given answers in order and records what each call asked for."""

    def __init__(self, answers: list[CallResult]) -> None:
        self.answers = list(answers)
        self.calls: list[dict] = []

    async def chat(self, messages, *, mode, task_type, difficulty, max_tokens) -> CallResult:
        self.calls.append({"messages": messages, "max_tokens": max_tokens, "difficulty": difficulty})
        return self.answers.pop(0)

    async def suggest(self, task_type, difficulty, mode):
        return None


def answer(text: str, finish: str = "stop") -> CallResult:
    return CallResult(text=text, model="fake/m", tokens_in=10, tokens_out=10, cost_usd=0.001, finish_reason=finish)


def one_plan(*subs):
    return validate_plan({"subtasks": [
        {"id": sid, "title": sid, "instruction": f"do {sid}", "task_type": "code_generation",
         "difficulty": "easy", "depends_on": []} for sid in subs]}, 8)


# --- 1. every agent sees the whole spec --------------------------------------------------

def test_a_long_spec_reaches_the_agent_uncut():
    pool = ContextPool()
    spec = "Write module inventory.py. " + " ".join(f"rule{i}: detail;" for i in range(400)) + " END-OF-SPEC"
    pool.set_goal(spec)
    ctx = pool.build_context("write the code", [], budget_tokens=8000)
    assert "END-OF-SPEC" in ctx and "rule200" in ctx and "cut to fit" not in ctx


def test_spec_is_still_cut_when_it_alone_would_overflow():
    pool = ContextPool()
    pool.set_goal("x " * 20000)
    ctx = pool.build_context("write the code", [], budget_tokens=2000)
    assert "cut to fit" in ctx and ctx.rstrip().endswith("write the code")


# --- 2. cut-off answers are failures and get a bigger budget ------------------------------

def test_cut_off_detection():
    assert cut_off(answer("text", finish="length"))
    assert cut_off(answer("```python\ndef f(:\n"))
    assert cut_off(answer(fence(GOOD))) is None


def test_cut_off_answer_is_retried_with_double_the_tokens():
    router = ScriptedRouter([answer("```python\ndef half(", finish="length"), answer(fence(GOOD))])
    pool = ContextPool()
    records = asyncio.run(run_plan(one_plan("a"), router, pool, max_tokens=4000))
    assert records["a"].status == "done"
    assert [c["max_tokens"] for c in router.calls] == [4000, 8000]
    assert "def add" in pool.result("a")
    assert records["a"].attempts[0].error.startswith("cut off")


# --- 3. the integrator runs the tests and repairs once ------------------------------------

def test_main_block_skips_usage_snippets_and_tests():
    text = fence(GOOD) + "\nUsage:\n" + fence("print(add(1, 2))\n") + fence(TESTS)
    assert main_block(text) == GOOD
    assert modules_under_test([TESTS]) == ["calc"]


def test_run_check_passes_and_fails():
    assert run_check([("a", GOOD)], [TESTS]).passed
    bad = run_check([("a", BAD)], [TESTS])
    assert not bad.passed and bad.kind == "tests" and "assert" in bad.summary
    imported = run_check([("a", GOOD)], [])
    assert imported.kind == "import" and imported.passed, imported.summary
    broken = run_check([("a", "def add(a, b:\n")], [])
    assert broken.kind == "import" and not broken.passed


def test_failing_code_is_repaired_once_and_rechecked():
    pool = ContextPool()
    plan = one_plan("code", "tests")
    pool.add_result("code", fence(BAD))
    pool.add_result("tests", fence(TESTS))
    records = {sid: _done(sid) for sid in ("code", "tests")}
    router = ScriptedRouter([answer(fence(GOOD) + "\nFACT: add returns the sum")])
    checks = asyncio.run(verify_and_repair(plan, records, pool, router, mode="normal", max_tokens=4000,
                                           context_budget_tokens=8000, today="Sunday, 27 December 2026"))
    assert [c.passed for c in checks] == [False, True] and checks[1].round == 1
    assert len(router.calls) == 1, "only the code agent is asked to repair"
    assert "failed" in router.calls[0]["messages"][-1]["content"]
    assert "Today is Sunday" in router.calls[0]["messages"][0]["content"]
    assert pool.result("code") == fence(GOOD) and pool.facts() == ["add returns the sum"], "kept like any other answer"
    assert records["code"].cost_usd > 0 and records["code"].attempts[-1].cause == "repair"
    assert "passed after 1 repair round" in describe(checks)


def test_passing_code_is_not_touched():
    pool = ContextPool()
    plan = one_plan("code", "tests")
    pool.add_result("code", fence(GOOD))
    pool.add_result("tests", fence(TESTS))
    router = ScriptedRouter([])
    checks = asyncio.run(verify_and_repair(plan, {s: _done(s) for s in ("code", "tests")}, pool, router,
                                           mode="normal", max_tokens=4000, context_budget_tokens=8000))
    assert len(checks) == 1 and checks[0].passed and router.calls == []


def _done(sid):
    from floorch.executor import SubtaskRecord
    rec = SubtaskRecord(sid, sid, "code_generation", "easy", [])
    rec.status = "done"
    return rec


def test_failing_model_written_tests_are_not_called_proof_of_broken_code():
    from floorch.verify import Check
    text = describe([Check("tests", False, "1 failed"), Check("tests", False, "1 failed", round=1)])
    assert "can be wrong themselves" in text and "unfinished" not in text
