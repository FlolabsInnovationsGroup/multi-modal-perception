"""The task splitter's optional parts: buddy subtasks and recalled items. Without them nothing changes."""
from __future__ import annotations

import asyncio
import json

import pytest

from floorch.client import CallResult
from floorch.contracts import CONTEXT_CLOSE, CONTEXT_OPEN
from floorch.executor import BuddyOutcome, run_plan
from floorch.orchestrator import orchestrate
from floorch.plan import PlanError, make_plan, validate_plan
from floorch.pool import ContextPool, estimate_tokens

LONG = "Write a plan for the week, get the latest report from the right place, and send a short note to the team about it."


def st(sid, deps=(), agent=None, instruction=None):
    raw = {"id": sid, "title": sid, "instruction": instruction or f"do {sid}", "task_type": "writing", "difficulty": "easy",
           "depends_on": list(deps)}
    return {**raw, "agent": agent} if agent else raw


class Router:
    def __init__(self, plans=()):
        self.plans, self.prompts = list(plans), []

    async def chat(self, messages, *, mode, task_type, difficulty, max_tokens):
        self.prompts.append("\n".join(m["content"] for m in messages))
        text = self.plans.pop(0) if "manager of a small team" in messages[0]["content"] else "done"
        return CallResult(text=text, model="fake/m", tokens_in=5, tokens_out=5)

    async def suggest(self, task_type, difficulty, mode):
        return None


def test_a_plan_may_give_a_part_to_an_offered_buddy():
    plan = validate_plan({"subtasks": [st("a", agent="buddy:neuro"), st("b", ["a"])]}, 8, {"neuro"}, 3)
    assert plan.subtasks[0].buddy == "neuro" and plan.subtasks[1].buddy is None


@pytest.mark.parametrize("subtasks, limit, message", [
    ([st("a", agent="buddy:other")], 3, "is not one of"),
    ([st("a", agent="neuro")], 3, "is not one of"),
    ([st("a"), st("b", ["a"], agent="buddy:neuro")], 3, "must not depend"),
    ([st("a", agent="buddy:neuro"), st("b", agent="buddy:neuro")], 1, "limit is 1"),
])
def test_bad_buddy_subtasks_are_rejected(subtasks, limit, message):
    with pytest.raises(PlanError, match=message):
        validate_plan({"subtasks": subtasks}, 8, {"neuro"}, limit)


def test_an_agent_nobody_offered_is_ignored():
    assert validate_plan({"subtasks": [st("a", agent="buddy:neuro")]}, 8).subtasks[0].agent is None


def test_the_manager_hears_of_buddies_only_when_some_are_offered():
    answer = json.dumps({"subtasks": [st("a"), st("b")]})
    plain, offered, no_hops = Router([answer]), Router([answer]), Router([answer])
    asyncio.run(make_plan(plain, LONG, 8))
    asyncio.run(make_plan(offered, LONG, 8, [("neuro", "Neuro Buddy", "EEG.")], 2))
    asyncio.run(make_plan(no_hops, LONG, 8, [("neuro", "Neuro Buddy", "EEG.")], 0))
    assert "buddy" not in plain.prompts[0] and "buddy" not in no_hops.prompts[0]
    assert "neuro: Neuro Buddy. EEG." in offered.prompts[0] and "At most 2 subtasks" in offered.prompts[0]


def run(subtasks, runner, router=None):
    plan = validate_plan({"subtasks": subtasks}, 8, {"neuro"}, 3)
    pool = ContextPool()
    router = router or Router()
    return asyncio.run(run_plan(plan, router, pool, buddy_runner=runner)), pool, router


def test_a_buddy_gets_its_instruction_only_and_others_get_its_result():
    seen = []

    async def runner(sub):
        seen.append(sub.instruction)
        return BuddyOutcome(True, "index 2.1", "answered by Neuro Buddy")
    records, pool, router = run([st("a", agent="buddy:neuro", instruction="ask for the index"), st("b", ["a"])], runner)
    assert seen == ["ask for the index"] and records["a"].model == "buddy:neuro" and records["a"].status == "done"
    assert pool.result("a") == "index 2.1" and "index 2.1" in router.prompts[0] and len(router.prompts) == 1


@pytest.mark.parametrize("broken", ["refuses", "raises", "absent"])
def test_a_failing_buddy_skips_its_dependents_and_leaks_nothing(broken):
    async def runner(sub):
        if broken == "raises":
            raise RuntimeError("secret text")
        return BuddyOutcome(False, why="Neuro Buddy: not available")
    records, _, _ = run([st("a", agent="buddy:neuro"), st("b", ["a"]), st("c")], None if broken == "absent" else runner)
    assert [records[x].status for x in "abc"] == ["failed", "skipped", "done"]
    assert "secret" not in records["a"].why and records["a"].why


def test_an_agent_sees_the_recalled_items_closest_to_its_part_fenced_and_within_its_share():
    pool = ContextPool(memory_share=0.25)
    pool.add_memory([("memories:1", "[1] (memory, work) The budget is 18,000 euros."),
                     ("knowledge:2", "[2] (knowledge, hr/leave.md) Interns get ten days of leave."),
                     ("memories:3", "[3] (memory, other) " + "long filler text " * 400)])
    context = pool.build_context("write about intern leave", [], budget_tokens=800)
    assert context.index("ten days of leave") < context.index("18,000 euros"), "closest first"
    assert "long filler" not in context and CONTEXT_OPEN in context and CONTEXT_CLOSE in context
    assert context.rstrip().endswith("write about intern leave") and estimate_tokens(context) <= 800


def test_recalled_items_are_never_written_to_disk(tmp_path):
    answer = json.dumps({"subtasks": [st("a"), st("b")]})
    result = asyncio.run(orchestrate(LONG, Router([answer]), runs_dir=tmp_path, verify=False,
                                     memory_lines=[("memories:1", "[1] (memory) my secret plan")]))
    saved = b"".join(p.read_bytes() for p in result.run_dir.rglob("*") if p.is_file())
    assert b"secret plan" not in saved and b"memories:1" in saved


def test_a_ready_plan_is_not_planned_again():
    router = Router()
    plan = validate_plan({"subtasks": [st("a"), st("b")]}, 8)
    result = asyncio.run(orchestrate(LONG, router, plan=plan, save=False, verify=False))
    assert result.manager_calls == [] and not any("manager of a small team" in p for p in router.prompts)
