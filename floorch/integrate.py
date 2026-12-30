"""The integrator: puts the agents' results together into one answer.

The parts themselves are joined in plan order without a model rewriting them,
so no code or text is lost or paraphrased and no tokens are spent regenerating
it. One small call (eco mode, labelled as an easy code review or writing task)
then acts as the reviewer: it reads the parts and writes how they fit together
and any mismatch it sees. A one-subtask run needs no integrator at all.
"""
from __future__ import annotations

from typing import Optional

from .client import CallResult, Router
from .executor import SubtaskRecord
from .plan import Plan
from .pool import ContextPool
from .prompts import data_block, system_for

REVIEWER_SYSTEM = """You are the integrator of a team of AI agents. Their results are below, in order.
Do not rewrite them. Write a short note (at most 200 words) for the user:
1. One or two sentences on what was produced and how the parts fit together.
2. Any inconsistency between the parts (mismatched names, files, formats, missing pieces),
   each as one bullet with the subtask ids. Say "No inconsistencies found." if there are none.
3. The order in which to use the parts, if it matters."""

REVIEWER_MODE = "eco"


async def integrate(
    task: str, plan: Plan, records: dict[str, SubtaskRecord], pool: ContextPool, router: Router,
    review_budget_tokens: int = 6000, checks_note: str = "",
) -> tuple[str, Optional[CallResult]]:
    done = [s for s in plan.subtasks if records[s.id].status == "done"]
    missing = [s for s in plan.subtasks if records[s.id].status != "done"]

    if not plan.split:
        if done:
            return pool.result(done[0].id) or "", None
        return f"The task could not be completed: {records[plan.subtasks[0].id].why}", None

    sections = [f"## {s.id}: {s.title}\n\n{pool.result(s.id)}" for s in done]
    gaps = [f"- {s.id} ({s.title}): {records[s.id].status}, {records[s.id].why}" for s in missing]

    review: Optional[CallResult] = None
    note = ""
    if done:
        per_part = review_budget_tokens // max(len(done), 1)
        material = "\n\n".join(f"### {s.id}: {s.title}\n{pool.result_for_prompt(s.id, per_part)}" for s in done)
        if gaps:                       # why a buddy gave no answer is the buddy's text: data, like its answers
            listed = "\n".join(gaps)
            material += "\n\nNot completed:\n" + (data_block(listed) if any(s.agent for s in missing) else listed)
        if checks_note:
            material += "\n\nWhat happened when the code was run:\n" + checks_note
        task_type = "code_review" if any((records[s.id].task_type or "").startswith("code") for s in done) else "writing"
        review = await router.chat(
            [{"role": "system", "content": system_for(REVIEWER_SYSTEM, material)},
             {"role": "user", "content": f"Task: {task}\n\n{material}\n\n"
                                         "Now write only the short note (at most 200 words) in the three parts asked."}],
            mode=REVIEWER_MODE, task_type=task_type, difficulty="easy", max_tokens=1500,
        )
        note = review.text.strip() if review.ok else f"(The reviewer call failed: {review.error})"

    parts = ["# Result", "## Integrator's note", note or "(no parts finished)"]
    if checks_note:
        parts += ["## Checks run by the integrator", checks_note]
    if gaps:
        parts += ["## Not completed", "\n".join(gaps)]
    parts += sections
    return "\n\n".join(parts), review
