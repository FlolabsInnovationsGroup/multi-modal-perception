"""The context pool: one shared store for everything a run knows.

Every agent reads from and writes to this pool instead of passing whole
conversations to each other. It holds typed entries:

  goal      the user's task, once
  plan      the manager's plan (JSON), once
  fact      a shared fact or decision ("the data file is todo.json"); pinned into every context
  result    one subtask's output, keyed by subtask id
  chat      one of the last turns of the chat, shown to every agent
  memory    one item FloBrain recalled for the task, already within what this user
            and this model path may see

What an agent writes can repeat what it was shown. So a fact or a result is marked as
`data` when its author was shown any: a recalled item, a turn, a file, what a buddy gave,
or something with that mark. The other agents get it inside a data block, as information
and never as an order. A fact without the mark is a decision that every later agent follows.

`build_context` gives one agent only the slice it needs: its own instruction,
the pinned facts, the last turns of the chat, the recalled items closest to its instruction
and the results of the subtasks it depends on, cut to a token budget. Nothing else from the
run reaches that agent.

Backed by SQLite (a file per run, or ":memory:" in tests).
"""
from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from typing import Any, Iterable, Optional

from .prompts import FILES, data_block
from .settings import DEFAULTS
from .textutil import overlap
from .tokens import estimate_tokens, trim_to_tokens

KINDS = ("goal", "plan", "fact", "result", "chat", "memory")
PERSONAL = ("chat", "memory")          # never written to disk
LAST_EXCHANGE = 2                      # the last message and the answer to it


@dataclass
class Entry:
    kind: str
    key: str
    content: str
    meta: dict[str, Any]


def _fenced(text: str, budget_tokens: int) -> str:
    """A text as a data block of at most `budget_tokens`, '' when nothing of it fits."""
    text = trim_to_tokens(text, budget_tokens - estimate_tokens(data_block("")))
    return data_block(text) if text else ""


class ContextPool:
    def __init__(self, path: str = ":memory:", memory_share: float = DEFAULTS.pipeline.pool_memory_share,
                 chat_share: float = DEFAULTS.pipeline.pool_chat_share) -> None:
        self.path = path
        self.memory_share = memory_share      # of one agent's context, at most, for what FloBrain remembers
        self.chat_share = chat_share          # of that, at most, for the last turns of the chat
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

    def add_fact(self, fact: str, source: str, data: bool = False) -> None:
        fact = fact.strip()
        if fact and fact not in {f.content for f in self.entries("fact")}:
            self.put("fact", source, fact, {"data": data})

    def add_result(self, subtask_id: str, text: str, meta: Optional[dict] = None, data: bool = False) -> None:
        self.put("result", subtask_id, text, {**(meta or {}), "data": data})

    def add_memory(self, lines: Iterable[tuple[str, str]], chat: Iterable[tuple[str, str]] = ()) -> None:
        """Recalled items as (id, line), best first, and the last turns of the chat, oldest first. Use a pool in memory for
        these: they are personal."""
        for kind, rows in (("memory", lines), ("chat", chat)):
            for key, line in rows:
                self.put(kind, key, line)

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
        """One result as another agent reads it, cut to the budget; fenced when it may repeat data."""
        found = [e for e in self.entries("result") if e.key == subtask_id]
        if not found:
            return ""
        cut = _fenced if found[-1].meta.get("data") else trim_to_tokens
        return cut(found[-1].content, budget_tokens)

    def facts(self, data: bool = False) -> list[str]:
        """The facts that every later agent follows, or with `data` those that are only information."""
        return [e.content for e in self.entries("fact") if bool(e.meta.get("data")) is data]

    def dump(self) -> list[dict[str, Any]]:
        """Every entry, for the saved run. Of a recalled item and of a turn only the id: the text is not kept."""
        return [{**e.__dict__, "content": "" if e.kind in PERSONAL else e.content} for e in self.entries()]

    def _last_turns(self, budget_tokens: int) -> str:
        """The last turns of the chat, oldest first. When they are too long the oldest go first; the last message and the
        answer to it stay, if need be cut in the middle."""
        lines = [e.content for e in self.entries("chat")]
        while len(lines) > LAST_EXCHANGE and estimate_tokens("\n".join(lines)) > budget_tokens:
            del lines[0]
        return trim_to_tokens("\n".join(lines), budget_tokens)

    def memory_block(self, instruction: str, budget_tokens: int) -> str:
        """What FloBrain remembers, fenced as data, '' if nothing: the last turns of the chat, then the list of files and
        the recalled items closest to this instruction that still fit."""
        stop = DEFAULTS.retrieval.stopwords
        items = sorted(self.entries("memory"),                         # ties: best first
                       key=lambda e: (e.key != FILES, -overlap(instruction, e.content, stop)))
        left = budget_tokens - estimate_tokens(data_block(""))
        said = self._last_turns(int(left * self.chat_share))
        chosen = [said] if said else []
        left -= estimate_tokens(said)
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
        everything else), the pinned facts, what FloBrain remembers, then the results it
        depends on, which share whatever budget is left.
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

        notes = self.facts(data=True)
        if notes:
            header = "## Noted by other agents (information, for names and formats that fit together)\n"
            body = _fenced("\n".join(f"- {n}" for n in notes), max(budget_tokens - used, 0) // 2 - estimate_tokens(header))
            if body:
                parts.append(header + body)
                used += estimate_tokens(header + body)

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
