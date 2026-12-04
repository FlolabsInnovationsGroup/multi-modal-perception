"""Load and schema-check benchmark items; derive the held-out split.

Item format: flobench/SPEC.md, "Item file format". One JSON object per line.
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Optional

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from flobench import CASE_CLASSES, DIFFICULTIES, EDGE_KINDS, ITEMS_DIR, SOURCES, TASK_TYPES

ID_RE = re.compile(r"^(?P<task>[a-z_]+)-(?P<diff>[eh])-(?P<cls>[te])-(?P<num>\d{3,})$")


class Item(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str = Field(min_length=1)
    task_type: str
    difficulty: str
    case_class: str
    edge_kind: Optional[str] = None
    source: str = "synthetic"
    prompt: str = Field(min_length=1)
    system: Optional[str] = None
    max_tokens: Optional[int] = Field(default=None, gt=0, le=200_000)
    grader: dict[str, Any]
    reference: Optional[str] = None
    wrong: Optional[str] = None
    tags: list[str] = Field(default_factory=list)
    notes: str = ""
    selftest: bool = True

    @field_validator("task_type")
    @classmethod
    def _task(cls, v: str) -> str:
        if v not in TASK_TYPES:
            raise ValueError(f"task_type {v!r} is not one of {', '.join(TASK_TYPES)}")
        return v

    @field_validator("difficulty")
    @classmethod
    def _diff(cls, v: str) -> str:
        if v not in DIFFICULTIES:
            raise ValueError(f"difficulty {v!r} is not one of {', '.join(DIFFICULTIES)}")
        return v

    @field_validator("case_class")
    @classmethod
    def _case(cls, v: str) -> str:
        if v not in CASE_CLASSES:
            raise ValueError(f"case_class {v!r} is not one of {', '.join(CASE_CLASSES)}")
        return v

    @field_validator("edge_kind")
    @classmethod
    def _edge(cls, v: Optional[str]) -> Optional[str]:
        if v is not None and v not in EDGE_KINDS:
            raise ValueError(f"edge_kind {v!r} is not one of {', '.join(EDGE_KINDS)}")
        return v

    @field_validator("source")
    @classmethod
    def _source(cls, v: str) -> str:
        if v not in SOURCES:
            raise ValueError(f"source {v!r} is not one of {', '.join(SOURCES)}")
        return v

    @property
    def split(self) -> str:
        return split_of(self.id)

    def content_hash(self) -> str:
        """Short hash of the item, recorded with each result so stale results can be spotted."""
        blob = json.dumps(self.model_dump(mode="json"), sort_keys=True, ensure_ascii=False)
        return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:12]


def split_of(item_id: str) -> str:
    """`heldout` if int(sha256(id)[:8], 16) % 5 == 0, else `dev` (SPEC). Never stored."""
    digest = hashlib.sha256(item_id.encode("utf-8")).hexdigest()
    return "heldout" if int(digest[:8], 16) % 5 == 0 else "dev"


def semantic_errors(item: Item) -> list[str]:
    """Checks across fields that the pydantic schema cannot express."""
    errors: list[str] = []
    m = ID_RE.match(item.id)
    if not m:
        errors.append(f"id {item.id!r} does not match <task>-<e|h>-<t|e>-<NNN>")
    else:
        if m["task"] != item.task_type:
            errors.append(f"id prefix {m['task']!r} does not match task_type {item.task_type!r}")
        if m["diff"] != item.difficulty[0]:
            errors.append(f"id difficulty letter {m['diff']!r} does not match difficulty {item.difficulty!r}")
        if m["cls"] != item.case_class[0]:
            errors.append(f"id case letter {m['cls']!r} does not match case_class {item.case_class!r}")
    if item.case_class == "edge" and item.edge_kind is None:
        errors.append("case_class is edge but edge_kind is missing")
    if item.case_class != "edge" and item.edge_kind is not None:
        errors.append(f"edge_kind {item.edge_kind!r} is set but case_class is {item.case_class!r}")
    if item.selftest:
        if item.reference is None:
            errors.append("reference is missing (needed by the self-test; set selftest false only for judge items)")
        if item.wrong is None:
            errors.append("wrong is missing (needed by the self-test; set selftest false only for judge items)")
    return errors


@dataclass
class LoadProblem:
    path: Path
    line: int
    item_id: str
    message: str

    def __str__(self) -> str:
        where = f"{self.path}:{self.line}" if self.line else str(self.path)
        ident = f" [{self.item_id}]" if self.item_id else ""
        return f"{where}{ident}: {self.message}"


@dataclass
class LoadedItem:
    item: Item
    path: Path
    line: int


@dataclass
class LoadResult:
    items: list[LoadedItem] = field(default_factory=list)
    problems: list[LoadProblem] = field(default_factory=list)


def _format_validation(exc: ValidationError) -> list[str]:
    out = []
    for err in exc.errors():
        loc = ".".join(str(p) for p in err.get("loc", ())) or "item"
        msg = err.get("msg", "invalid")
        if err.get("type") == "extra_forbidden":
            msg = "unknown field"
        elif err.get("type") == "missing":
            msg = "missing required field"
        out.append(f"{loc}: {msg}")
    return out


def load_file(path: Path, *, check_graders: bool = True) -> LoadResult:
    """Parse one .jsonl file. Every problem is reported with file and line; good items are kept."""
    from flobench.graders import check_grader_spec  # local import: graders imports nothing from here

    path = Path(path)
    result = LoadResult()
    try:
        raw = path.read_bytes()
    except OSError as exc:
        result.problems.append(LoadProblem(path, 0, "", f"cannot read file: {exc}"))
        return result
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        result.problems.append(LoadProblem(path, 0, "", f"file is not UTF-8: {exc}"))
        return result
    if text.startswith("﻿"):
        result.problems.append(LoadProblem(path, 1, "", "file starts with a byte-order mark; save as UTF-8 without BOM"))
        text = text[1:]
    expected_task = path.stem
    for lineno, line in enumerate(text.splitlines(), start=1):
        if not line.strip():
            result.problems.append(LoadProblem(path, lineno, "", "blank line"))
            continue
        try:
            data = json.loads(line)
        except json.JSONDecodeError as exc:
            result.problems.append(LoadProblem(path, lineno, "", f"invalid JSON: {exc.msg} (column {exc.colno})"))
            continue
        if not isinstance(data, dict):
            result.problems.append(LoadProblem(path, lineno, "", "line is not a JSON object"))
            continue
        item_id = str(data.get("id", "")) if isinstance(data.get("id"), str) else ""
        try:
            item = Item.model_validate(data)
        except ValidationError as exc:
            for msg in _format_validation(exc):
                result.problems.append(LoadProblem(path, lineno, item_id, msg))
            continue
        problems = semantic_errors(item)
        if expected_task in TASK_TYPES and item.task_type != expected_task:
            problems.append(f"task_type {item.task_type!r} is in file {path.name} (expected {item.task_type}.jsonl)")
        if check_graders:
            problems.extend(f"grader: {m}" for m in check_grader_spec(item.grader))
        for msg in problems:
            result.problems.append(LoadProblem(path, lineno, item.id, msg))
        if not problems:
            result.items.append(LoadedItem(item, path, lineno))
    return result


def item_files(paths: Optional[Iterable[Path]] = None, items_dir: Optional[Path] = None) -> list[Path]:
    """Explicit paths (files or directories), or every *.jsonl in the items directory."""
    if paths is not None:
        out: list[Path] = []
        for p in paths:
            p = Path(p)
            out.extend(sorted(p.glob("*.jsonl")) if p.is_dir() else [p])
        return out
    return sorted(Path(items_dir or ITEMS_DIR).glob("*.jsonl"))


def load_items(
    paths: Optional[Iterable[Path]] = None,
    items_dir: Optional[Path] = None,
    *,
    check_graders: bool = True,
) -> LoadResult:
    """Load many files; adds a problem for each id seen more than once."""
    total = LoadResult()
    seen: dict[str, LoadedItem] = {}
    for path in item_files(paths, items_dir):
        res = load_file(path, check_graders=check_graders)
        total.problems.extend(res.problems)
        for li in res.items:
            first = seen.get(li.item.id)
            if first is not None:
                total.problems.append(
                    LoadProblem(li.path, li.line, li.item.id, f"duplicate id (first seen at {first.path}:{first.line})")
                )
                continue
            seen[li.item.id] = li
            total.items.append(li)
    return total


def select(
    items: Iterable[Item],
    *,
    tasks: Optional[Iterable[str]] = None,
    difficulties: Optional[Iterable[str]] = None,
    split: str = "all",
    limit: Optional[int] = None,
) -> list[Item]:
    """Filter items; `limit` applies per (task, difficulty) cell, in id order."""
    if split not in ("dev", "heldout", "all"):
        raise ValueError("split must be dev, heldout or all")
    tasks = set(tasks) if tasks else None
    difficulties = set(difficulties) if difficulties else None
    chosen = [
        it
        for it in sorted(items, key=lambda i: i.id)
        if (tasks is None or it.task_type in tasks)
        and (difficulties is None or it.difficulty in difficulties)
        and (split == "all" or it.split == split)
    ]
    if limit is None:
        return chosen
    counts: dict[tuple[str, str], int] = {}
    out = []
    for it in chosen:
        key = (it.task_type, it.difficulty)
        if counts.get(key, 0) < limit:
            counts[key] = counts.get(key, 0) + 1
            out.append(it)
    return out
