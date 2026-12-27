"""The context pool: one shared store for everything a run knows.

Every agent reads from and writes to this pool instead of passing whole
conversations to each other. It holds typed entries:

  goal      the user's task, once
  plan      the manager's plan (JSON), once
  fact      a shared fact or decision every later agent must respect
            ("the data file is todo.json"); pinned into every context
  result    one subtask's output, keyed by subtask id
  memory    one item FloBrain recalled for the task, already within what this user
            and this model path may see

`build_context` gives one agent only the slice it needs: its own instruction,
the pinned facts, the recalled items closest to its instruction and the results of
the subtasks it depends on, cut to a token budget. Nothing else from the run reaches
that agent.

Backed by SQLite (a file per run, or ":memory:" in tests).
"""
from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from typing import Any, Iterable, Optional

from .prompts import data_block
from .settings import DEFAULTS
from .textutil import overlap

KINDS = ("goal", "plan", "fact", "result", "memory")


def estimate_tokens(text: str) -> int:
    """Rough token count: about four characters a token for English and code."""
    return (len(text) + 3) // 4


def trim_to_tokens(text: str, budget: int) -> str:
    """Cut text to about `budget` tokens, keeping its start and its end."""
    if budget <= 0:
        return ""
    if estimate_tokens(text) <= budget:
        return text
    keep = budget * 4
    marker = "\n[... cut to fit the context budget ...]\n"
    head = int(keep * 0.7)
    tail = max(keep - head - len(marker), 0)
    return text[:head] + marker + (text[-tail:] if tail else "")


@dataclass
class Entry:
    kind: str
    key: str
    content: str
    meta: dict[str, Any]


class ContextPool:
    def __init__(self, path: str = ":memory:", memory_share: float = DEFAULTS.pipeline.pool_memory_share) -> None:
        self.path = path
        self.memory_share = memory_share      # of one agent's context, at most, for recalled items
        self.db = sqlite3.connect(path)
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS entries ("
            " seq INTEGER PRIMARY KEY AUTOINCREMENT,"
            " kind TEXT NOT NULL, key TEXT NOT NULL, content TEXT NOT NULL,"
            " meta TEXT NOT NULL DEFAULT '{}',"
            " created TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)"
        )
        self.db.commit()

    # --- writing -------------------------------------------------------------
    def put(self, kind: str, key: str, content: str, meta: Optional[dict] = None) -> None:
        if kind not in KINDS:
            raise ValueError(f"unknown entry kind {kind!r}")
        self.db.execute(
            "INSERT INTO entries (kind, key, content, meta) VALUES (?, ?, ?, ?)",
            (kind, key, content, json.dumps(meta or {})),
        )
        self.db.commit()

    def set_goal(self, goal: str) -> None:
        self.put("goal", "goal", goal)

    def set_plan(self, plan: dict) -> None:
        self.put("plan", "plan", json.dumps(plan, indent=1))

    def add_fact(self, fact: str, source: str) -> None:
        fact = fact.strip()
        if fact and fact not in {f.content for f in self.entries("fact")}:
            self.put("fact", source, fact)

    def add_result(self, subtask_id: str, text: str, meta: Optional[dict] = None) -> None:
        self.put("result", subtask_id, text, meta)

    def add_memory(self, lines: Iterable[tuple[str, str]]) -> None:
        """Recalled items as (id, line), best first. Use a pool in memory for these: they are personal."""
        for key, line in lines:
            self.put("memory", key, line)

    # --- reading -------------------------------------------------------------
    def entries(self, kind: Optional[str] = None) -> list[Entry]:
        sql, args = "SELECT kind, key, content, meta FROM entries", ()
        if kind:
            sql, args = sql + " WHERE kind = ?", (kind,)
        rows = self.db.execute(sql + " ORDER BY seq", args).fetchall()
        return [Entry(k, key, c, json.loads(m)) for k, key, c, m in rows]

    def goal(self) -> str:
        found = self.entries("goal")
        return found[-1].content if found else ""

    def result(self, subtask_id: str) -> Optional[str]:
        found = [e for e in self.entries("result") if e.key == subtask_id]
        return found[-1].content if found else None

    def result_for_prompt(self, subtask_id: str, budget_tokens: int) -> str:
        """One result as another agent reads it, cut to the budget. What a buddy gave is a tool's text, so
        it goes in fenced, as data."""
        found = [e for e in self.entries("result") if e.key == subtask_id]
        if not found or not found[-1].meta.get("agent"):
            return trim_to_tokens(found[-1].content if found else "", budget_tokens)
        text = trim_to_tokens(found[-1].content, budget_tokens - estimate_tokens(data_block("")))
        return data_block(text) if text else ""

    def facts(self) -> list[str]:
        return [e.content for e in self.entries("fact")]

    def dump(self) -> list[dict[str, Any]]:
        """Every entry, for the saved run. Of a recalled item only its id: its text is not kept."""
        return [{**e.__dict__, "content": "" if e.kind == "memory" else e.content} for e in self.entries()]

    def memory_block(self, instruction: str, budget_tokens: int) -> str:
        """The recalled items closest to this instruction that fit, fenced as data. '' if none fit."""
        stop = DEFAULTS.retrieval.stopwords
        items = sorted(self.entries("memory"), key=lambda e: -overlap(instruction, e.content, stop))   # ties: best first
        left = budget_tokens - estimate_tokens(data_block(""))
        chosen = []
        for entry in items:
            cost = estimate_tokens(entry.content + "\n")
            if cost <= left:
                chosen.append(entry.content)
                left -= cost
        return "## What FloBrain remembers\n" + data_block("\n".join(chosen)) if chosen else ""

    # --- the slice one agent sees ----------------------------------------------
    def build_context(self, instruction: str, depends_on: Iterable[str], budget_tokens: int) -> str:
        """The context for one subtask, within `budget_tokens`.

        Order of priority: the subtask's own instruction (never cut), the original task
        (the spec every part must meet, kept whole unless it alone would crowd out
        everything else), the pinned facts, then the results it depends on, which share
        whatever budget is left.
        """
        parts = [f"## Your subtask\n{instruction.strip()}"]
        used = estimate_tokens(parts[0])

        goal = self.goal()
        if goal:
            block = ("## The original task (the spec: use its exact names, signatures, formats and rules; "
                     "do only your own subtask)\n" + trim_to_tokens(goal, max(budget_tokens - used, 0) * 3 // 4))
            parts.append(block)
            used += estimate_tokens(block)

        facts = self.facts()
        if facts:
            block = "## Shared facts and decisions (follow these)\n" + "\n".join(f"- {f}" for f in facts)
            block = trim_to_tokens(block, max(budget_tokens - used, 0) // 2)
            if block:
                parts.append(block)
                used += estimate_tokens(block)

        remembered = self.memory_block(instruction, int(max(budget_tokens - used, 0) * self.memory_share))
        if remembered:
            parts.append(remembered)
            used += estimate_tokens(remembered)

        deps = [d for d in depends_on if self.result(d)]
        if deps:
            share = max(budget_tokens - used, 0) // len(deps)
            for dep_id in deps:
                header = f"## Result of subtask {dep_id}\n"
                body = self.result_for_prompt(dep_id, share - estimate_tokens(header))
                if body:
                    parts.append(header + body)

        return "\n\n".join(reversed_order(parts))


def reversed_order(parts: list[str]) -> list[str]:
    """Show orientation first and the agent's own instruction last, where models attend most."""
    head, rest = parts[0], parts[1:]
    return rest + [head]
