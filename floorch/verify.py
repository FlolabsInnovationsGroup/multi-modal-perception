"""The integrator's check: run the code the agents wrote before handing it over.

For a run that produced Python, the integrator puts each code agent's main code
block into the module the tests import, runs the tests the test agent wrote from
the task's spec (or, with no tests, just imports the module), and, if that fails,
sends the failure output back to each code agent once to fix its part. The
outcome goes into the final answer, so the user sees whether the code was run.

The code runs in a fresh temporary folder, in an isolated interpreter (-I), with
a time limit. It is model-written code: keep it to machines where that is fine.
"""
from __future__ import annotations

import re
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from .client import Router
from .executor import WORKER_SYSTEM, Attempt, SubtaskRecord, cut_off
from .plan import Plan
from .pool import ContextPool
from .prompts import system_for

PY_BLOCK = re.compile(r"```(?:python|py)[^\n]*\n(.*?)```", re.DOTALL)
IMPORT_RE = re.compile(r"^\s*(?:from\s+([A-Za-z_]\w*)\s+import|import\s+([A-Za-z_]\w*))", re.MULTILINE)
NOT_THE_CODE = set(sys.stdlib_module_names) | {"pytest", "hypothesis", "numpy", "pandas"}
RUN_TIMEOUT_S = 60

REPAIR_PROMPT = """The integrator ran your code. It failed:

{output}

Fix your code so it meets the original task's spec. If a test contradicts the original task,
follow the task, not the test. Reply with your complete corrected code in one ```python block
(plus any FACT lines), nothing else."""


@dataclass
class Check:
    kind: str            # "tests" | "import" | "none"
    passed: bool
    summary: str         # the last lines of the run's output
    round: int = 0       # 0 = first check, 1 = after one repair round


def python_blocks(text: str) -> list[str]:
    return [b for b in PY_BLOCK.findall(text or "") if b.strip()]


def is_test_code(block: str) -> bool:
    return bool(re.search(r"^\s*def test_\w*\(", block, re.MULTILINE))


def main_block(text: str) -> Optional[str]:
    """An agent's code: its largest Python block that is not tests (usage snippets are smaller)."""
    blocks = [b for b in python_blocks(text) if not is_test_code(b)]
    return max(blocks, key=len) if blocks else None


def modules_under_test(tests: list[str]) -> list[str]:
    names = []
    for block in tests:
        for a, b in IMPORT_RE.findall(block):
            name = a or b
            if name not in NOT_THE_CODE and name not in names:
                names.append(name)
    return names


def split_parts(plan: Plan, records: dict[str, SubtaskRecord], pool: ContextPool):
    """(code parts in plan order as (subtask id, code), test blocks) from the finished subtasks."""
    code, tests = [], []
    for sub in plan.subtasks:
        if records[sub.id].status != "done":
            continue
        text = pool.result(sub.id) or ""
        test_blocks = [b for b in python_blocks(text) if is_test_code(b)]
        if test_blocks:
            tests += test_blocks
        else:
            block = main_block(text)
            if block:
                code.append((sub.id, block))
    return code, tests


def run_check(code: list[tuple[str, str]], tests: list[str]) -> Check:
    if not code:
        return Check("none", True, "no Python code to run")
    source = "\n\n".join(block for _, block in code)
    modules = modules_under_test(tests) or ["solution"]
    with tempfile.TemporaryDirectory(prefix="floorch-check-") as tmp:
        folder = Path(tmp)
        for name in modules:
            (folder / f"{name}.py").write_text(source, encoding="utf-8")
        if tests:
            (folder / "test_spec.py").write_text("\n\n".join(tests), encoding="utf-8")
            cmd, kind = [sys.executable, "-I", "-m", "pytest", "-q", "-p", "no:cacheprovider", "test_spec.py"], "tests"
        else:
            # -I keeps the interpreter isolated but drops the folder from sys.path, so add it back.
            cmd, kind = [sys.executable, "-I", "-c", f"import sys; sys.path.insert(0, '.'); import {modules[0]}"], "import"
        try:
            run = subprocess.run(cmd, cwd=folder, capture_output=True, text=True, timeout=RUN_TIMEOUT_S)
        except subprocess.TimeoutExpired:
            return Check(kind, False, f"timed out after {RUN_TIMEOUT_S}s")
    output = (run.stdout + run.stderr).strip().splitlines()
    return Check(kind, run.returncode == 0, "\n".join(output[-40:]))


async def verify_and_repair(
    plan: Plan, records: dict[str, SubtaskRecord], pool: ContextPool, router: Router, *,
    mode: str, max_tokens: int, context_budget_tokens: int, rounds: int = 1,
) -> list[Check]:
    code, tests = split_parts(plan, records, pool)
    checks = [run_check(code, tests)]
    for n in range(1, rounds + 1):
        if checks[-1].passed or not code:
            break
        by_id = {s.id: s for s in plan.subtasks}
        for sid, _ in code:
            sub, rec = by_id[sid], records[sid]
            context = pool.build_context(sub.instruction, sub.depends_on, context_budget_tokens)
            messages = [{"role": "system", "content": system_for(WORKER_SYSTEM, context)},
                        {"role": "user", "content": context},
                        {"role": "assistant", "content": pool.result(sid) or ""},
                        {"role": "user", "content": REPAIR_PROMPT.format(output=checks[-1].summary)}]
            call = await router.chat(messages, mode=mode, task_type=rec.task_type, difficulty=rec.difficulty,
                                     max_tokens=max_tokens * 2)
            rec.attempts.append(Attempt(mode, rec.task_type, rec.difficulty, call.model, "repair",
                                        call.tokens_in, call.tokens_out, call.cost_usd, call.latency_ms,
                                        call.error or cut_off(call)))
            rec.tokens_in += call.tokens_in
            rec.tokens_out += call.tokens_out
            rec.cost_usd += call.cost_usd or 0.0
            rec.latency_ms += call.latency_ms
            if call.ok and not cut_off(call) and main_block(call.text):
                pool.add_result(sid, call.text.strip(), {"model": call.model, "repair_round": n})
        code, tests = split_parts(plan, records, pool)
        check = run_check(code, tests)
        check.round = n
        checks.append(check)
    return checks


def describe(checks: list[Check]) -> str:
    """The integrator's report on what it ran, for the final answer."""
    first, last = checks[0], checks[-1]
    if first.kind == "none":
        return "No Python code was produced, so nothing was run."
    what = "the tests written from the spec" if first.kind == "tests" else "an import of the module (no tests were written)"
    if first.passed:
        verdict = "passed on the first run."
    elif last.passed:
        verdict = f"failed at first and passed after {last.round} repair round(s)."
    else:
        verdict = (f"still failing after {last.round} repair round(s). The tests were written by a model "
                   "from the spec and can be wrong themselves: read the failures below before trusting "
                   "either the code or the tests.")
        if last.kind == "import":
            verdict = f"the module still does not import after {last.round} repair round(s). Treat the code as unfinished."
    return f"The integrator ran {what}: {verdict}\n\n```text\n{last.summary}\n```"
