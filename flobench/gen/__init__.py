"""Procedural generators for hard FloBench items. Contract: flobench/gen/CONTRACT.md.

Each generator builds one item from a seeded random source and a difficulty level (1 to 5),
and computes the answer key in code, so every answer is right by construction and the level
can be raised when models catch up. Generators live in modules named `g_*.py` in this package
and register themselves with `@register`; `discover()` imports them all.

    python -m flobench generate --out flobench/items_hard --seed 2026 --per-level 6
"""
from __future__ import annotations

import importlib
import json
import pkgutil
import random
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable, Optional

from flobench import CASE_CLASSES, EDGE_KINDS, TASK_TYPES
from flobench.graders import check_grader_spec

LEVELS = (1, 2, 3, 4, 5)
MAX_PER_LEVEL = 99  # the id number reserves two digits for the index

# Levels are real-world user tiers (CONTRACT.md, "Levels are user tiers"). Tiers 1-2 are what FloRouter
# calls easy, tiers 3-5 hard, so one generated set covers both difficulty cells of the score table.
TIERS = {
    1: ("everyday", "Everyday user"),
    2: ("office", "Office power user"),
    3: ("builder", "Builder / vibe coder"),
    4: ("engineer", "Professional engineer"),
    5: ("systems", "Systems engineer / expert"),
}
LEVEL_DIFFICULTY = {1: "easy", 2: "easy", 3: "hard", 4: "hard", 5: "hard"}


class GenerationError(RuntimeError):
    """A generator produced an item that fails the schema or its own self-test."""


@dataclass(frozen=True)
class Draft:
    """What a generator returns: one item minus the fields the framework fills in."""

    prompt: str
    grader: dict
    reference: str  # must PASS the grader
    wrong: str  # must FAIL the grader: a plausible mistake, not gibberish
    max_tokens: int
    case_class: str = "typical"
    edge_kind: Optional[str] = None
    system: Optional[str] = None
    tags: tuple[str, ...] = ()
    notes: str = ""


@dataclass(frozen=True)
class Generator:
    name: str  # "<task_type>.<short name>", e.g. "reasoning.ledger"
    task_type: str
    code: int  # 1-9, unique within the task type; part of every item id
    make: Callable[[random.Random, int], Draft]
    description: str = ""
    levels: tuple[int, ...] = LEVELS  # the tiers this generator writes items for


_REGISTRY: dict[str, Generator] = {}


def register(name: str, task_type: str, code: int, description: str = "",
             levels: Iterable[int] = LEVELS) -> Callable:
    """Decorator for `make(rng, level) -> Draft`. `levels`: the tiers it covers (default all five)."""
    levels = tuple(sorted(set(levels)))
    if not levels or any(lv not in LEVELS for lv in levels):
        raise ValueError(f"levels must be a non-empty subset of {LEVELS}")
    if task_type not in TASK_TYPES:
        raise ValueError(f"unknown task_type {task_type!r}")
    if not name.startswith(task_type + "."):
        raise ValueError(f"generator name {name!r} must start with {task_type + '.'!r}")
    if not 1 <= code <= 9:
        raise ValueError("code must be 1-9")

    def deco(fn: Callable[[random.Random, int], Draft]) -> Callable[[random.Random, int], Draft]:
        clash = [g for g in _REGISTRY.values() if g.task_type == task_type and g.code == code and g.name != name]
        if clash:
            raise ValueError(f"code {code} already used by {clash[0].name}")
        _REGISTRY[name] = Generator(name, task_type, code, fn, description, levels)
        return fn

    return deco


def discover() -> dict[str, Generator]:
    """Import every `g_*` module in this package and return the registry, sorted by name."""
    for mod in pkgutil.iter_modules(__path__):
        if mod.name.startswith("g_"):
            importlib.import_module(f"{__name__}.{mod.name}")
    return dict(sorted(_REGISTRY.items()))


def item_rng(seed: int | str, name: str, level: int, index: int) -> random.Random:
    """The random source for one item. String seeding is stable across runs and platforms."""
    return random.Random(f"flobench-gen:{seed}:{name}:{level}:{index}")


def item_id(gen: Generator, level: int, index: int, case_class: str) -> str:
    return f"{gen.task_type}-{LEVEL_DIFFICULTY[level][0]}-{case_class[0]}-{gen.code}{level}{index:02d}"


def build_record(gen: Generator, draft: Draft, *, seed: int | str, level: int, index: int) -> dict:
    """Turn a draft into an item dict, and check it: schema, grader spec and self-test."""
    from flobench.items import Item, semantic_errors
    from flobench.validate import selftest

    where = f"{gen.name} level {level} index {index}"
    if draft.case_class not in CASE_CLASSES:
        raise GenerationError(f"{where}: case_class {draft.case_class!r}")
    if draft.edge_kind is not None and draft.edge_kind not in EDGE_KINDS:
        raise GenerationError(f"{where}: edge_kind {draft.edge_kind!r}")
    spec_problems = check_grader_spec(draft.grader)
    if spec_problems:
        raise GenerationError(f"{where}: grader spec: {'; '.join(spec_problems)}")
    record = {
        "id": item_id(gen, level, index, draft.case_class),
        "task_type": gen.task_type,
        "difficulty": LEVEL_DIFFICULTY[level],
        "case_class": draft.case_class,
        "edge_kind": draft.edge_kind,
        "source": "synthetic",
        "prompt": draft.prompt,
        "system": draft.system,
        "max_tokens": draft.max_tokens,
        "grader": draft.grader,
        "reference": draft.reference,
        "wrong": draft.wrong,
        "tags": [f"gen:{gen.name}", f"level:{level}", f"tier:{TIERS[level][0]}", f"seed:{seed}", *draft.tags],
        "notes": draft.notes,
    }
    try:
        item = Item(**record)
    except Exception as exc:  # pydantic ValidationError
        raise GenerationError(f"{where}: schema: {exc}") from exc
    problems = semantic_errors(item) + selftest(item)
    if problems:
        raise GenerationError(f"{where}: {'; '.join(problems)}")
    return record


def build(
    seed: int | str,
    per_level: int,
    *,
    levels: Iterable[int] = LEVELS,
    tasks: Optional[Iterable[str]] = None,
    names: Optional[Iterable[str]] = None,
    per_cell: Optional[int] = None,
) -> list[dict]:
    """Generate and check items. Same arguments, same items.

    `per_level`: items per generator per level. `per_cell`, when given, replaces it: items per
    (task, level) cell, shared between the generators covering the cell.
    """
    if not 1 <= per_level <= MAX_PER_LEVEL:
        raise ValueError(f"per_level must be 1-{MAX_PER_LEVEL}")
    if per_cell is not None and not 1 <= per_cell <= MAX_PER_LEVEL:
        raise ValueError(f"per_cell must be 1-{MAX_PER_LEVEL}")
    levels = list(levels)
    bad = [lv for lv in levels if lv not in LEVELS]
    if bad:
        raise ValueError(f"levels must be in {LEVELS}, got {bad}")
    gens = discover()
    tasks = set(tasks) if tasks else None
    names = set(names) if names else None
    if names:
        unknown = names - set(gens)
        if unknown:
            raise ValueError(f"unknown generator(s): {', '.join(sorted(unknown))}")
    chosen = [g for g in gens.values()
              if not (tasks and g.task_type not in tasks) and not (names and g.name not in names)]
    plan: list[tuple[Generator, int, int]] = []  # (generator, level, index)
    if per_cell:
        # The same number of items in every (task, level) cell, shared round-robin between the
        # generators that cover the cell, so cells with more generators do not get more items.
        for task in sorted({g.task_type for g in chosen}):
            for level in levels:
                covering = [g for g in chosen if g.task_type == task and level in g.levels]
                for i in range(per_cell if covering else 0):
                    plan.append((covering[i % len(covering)], level, i // len(covering)))
    else:
        for gen in chosen:
            plan.extend((gen, level, index) for level in levels if level in gen.levels for index in range(per_level))
    records = []
    for gen, level, index in plan:
        draft = gen.make(item_rng(seed, gen.name, level, index), level)
        records.append(build_record(gen, draft, seed=seed, level=level, index=index))
    return records


def write_items(records: list[dict], out_dir: Path, *, seed: int | str, per_level: int) -> dict:
    """Write `<task>.jsonl` files (sorted by id) and GENERATED.json. Replaces files for the tasks written."""
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    by_task: dict[str, list[dict]] = {}
    for r in records:
        by_task.setdefault(r["task_type"], []).append(r)
    for task, rows in by_task.items():
        rows.sort(key=lambda r: r["id"])
        with (out_dir / f"{task}.jsonl").open("w", encoding="utf-8", newline="\n") as fh:
            for r in rows:
                fh.write(json.dumps(r, ensure_ascii=False) + "\n")
    summary = {
        "note": "Generated by `python -m flobench generate`. Regenerate rather than edit by hand.",
        "seed": seed,
        "per_level_or_cell": per_level,
        "counts": {
            "by_task": dict(sorted(Counter(r["task_type"] for r in records).items())),
            "by_difficulty": dict(sorted(Counter(r["difficulty"] for r in records).items())),
            "by_generator": dict(sorted(Counter(r["tags"][0][4:] for r in records).items())),
            "by_case_class": dict(sorted(Counter(r["case_class"] for r in records).items())),
        },
    }
    (out_dir / "GENERATED.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    return summary


def cli_generate(args) -> int:
    gens = discover()
    if args.list:
        for g in gens.values():
            lv = "".join(str(x) for x in g.levels)
            print(f"{g.name:32} code {g.code}  levels {lv:5}  {g.description}")
        return 0
    try:
        records = build(args.seed, args.per_level, levels=args.levels or LEVELS, tasks=args.tasks,
                        names=args.generators, per_cell=args.per_cell)
    except (GenerationError, ValueError) as exc:
        print(f"error: {exc}")
        return 1
    if not records:
        print("no generators matched")
        return 1
    summary = write_items(records, args.out, seed=args.seed, per_level=args.per_cell or args.per_level)
    print(f"wrote {len(records)} items to {args.out}: {summary['counts']['by_task']}")
    return 0
