"""`python -m flobench validate [paths...]`: schema, ids, vocab, and the grader self-test."""
from __future__ import annotations

from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Iterable, Optional, TextIO

from flobench.graders import GradeContext, Verdict, contains_judge, grade, objective_part
from flobench.items import Item, LoadProblem, item_files, load_items


def selftest(item: Item, ctx: Optional[GradeContext] = None) -> list[str]:
    """Problems with an item's reference/wrong pair (empty list when the grader discriminates)."""
    ctx = ctx or GradeContext(model="selftest", prompt=item.prompt, system=item.system)
    problems: list[str] = []
    if contains_judge(item.grader):
        if item.selftest:
            problems.append('grader includes a judge: set "selftest": false (judge items are exempt)')
            return problems
    if not item.selftest:
        return problems
    ref: Verdict = grade(item.grader, item.reference or "", ctx)
    if ref.error:
        problems.append(f"self-test: grader error on reference: {ref.reason}")
    elif not ref.passed:
        problems.append(f"self-test: reference FAILS its own grader: {ref.reason}")
    wrong: Verdict = grade(item.grader, item.wrong or "", ctx)
    if wrong.error:
        problems.append(f"self-test: grader error on wrong: {wrong.reason}")
    elif wrong.passed:
        problems.append(f"self-test: wrong PASSES its own grader ({wrong.reason})")
    return problems


def judge_item_warnings(item: Item) -> list[str]:
    """For judge items (no self-test), the reference should at least pass the objective checks."""
    if item.selftest or not item.reference:
        return []
    obj = objective_part(item.grader)
    if obj is None:
        return []
    v = grade(obj, item.reference, GradeContext(model="selftest", prompt=item.prompt, system=item.system))
    if not v.passed:
        return [f"warning: reference fails the objective part of the grader: {v.reason}"]
    return []


def run_validate(paths: Optional[Iterable[Path]] = None, items_dir: Optional[Path] = None,
                 out: Optional[TextIO] = None, workers: int = 8) -> int:
    """Print one line per problem and one summary line per file. Returns the exit code."""
    import sys

    out = out or sys.stdout
    files = item_files(list(paths) if paths else None, items_dir)
    if not files:
        print("no item files found", file=out)
        return 1
    missing = [f for f in files if not Path(f).is_file()]
    loaded = load_items([f for f in files if Path(f).is_file()])
    problems: list[LoadProblem] = list(loaded.problems)
    problems.extend(LoadProblem(Path(f), 0, "", "file not found") for f in missing)

    def check(li):
        msgs = selftest(li.item)
        return li, msgs, judge_item_warnings(li.item)

    warnings: list[str] = []
    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        for li, msgs, warns in pool.map(check, loaded.items):
            problems.extend(LoadProblem(li.path, li.line, li.item.id, m) for m in msgs)
            warnings.extend(f"{li.path}:{li.line} [{li.item.id}]: {w}" for w in warns)

    for p in sorted(problems, key=lambda p: (str(p.path), p.line)):
        print(f"ERROR {p}", file=out)
    for w in warnings:
        print(w, file=out)

    bad_by_file = Counter(str(p.path) for p in problems)
    bad_lines = {(str(p.path), p.line) for p in problems}
    good = [li for li in loaded.items if (str(li.path), li.line) not in bad_lines]
    for f in files:
        mine = [li.item for li in good if str(li.path) == str(f)]
        cells = Counter((it.difficulty, it.case_class) for it in mine)
        cell_txt = ", ".join(
            f"{d}/{c}={cells.get((d, c), 0)}" for d in ("easy", "hard") for c in ("typical", "edge")
        )
        held = sum(1 for it in mine if it.split == "heldout")
        status = "OK" if not bad_by_file.get(str(f)) else f"{bad_by_file[str(f)]} problem(s)"
        print(f"{f}: {len(mine)} valid item(s) [{cell_txt}] heldout={held} -> {status}", file=out)
    total_bad = len(problems)
    print(f"{len(good)} valid item(s) in {len(files)} file(s); {total_bad} problem(s)", file=out)
    return 1 if total_bad else 0
