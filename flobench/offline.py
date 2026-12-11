"""Offline path: export answer sheets, import answers written elsewhere, grade them.

`export` writes prompts only. Sheet ids are opaque (`q<10 hex>`, derived from the
item id) because item ids encode difficulty and case class; MANIFEST.json maps
sheets to item ids and must NOT be given to answerers.

`import` grades answers with the same graders as live runs and appends result
lines in the same schema (`source: "offline"`, estimated tokens, no cost or latency).
"""
from __future__ import annotations

import hashlib
import json
import math
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Iterable, Optional

from flobench.config import Settings, load_settings
from flobench.graders import GradeContext, Verdict, contains_judge, grade
from flobench.items import Item, load_items, select
from flobench.llm import ChatResult, LiteLLMClient
from flobench.runner import RUN_META_FILE, ResultWriter, make_record, now_iso

SHEET_KEYS = ("id", "system", "prompt", "max_tokens")
LEAK_KEYS = {"grader", "reference", "wrong"}
MANIFEST = "MANIFEST.json"


def sheet_id(item_id: str) -> str:
    return "q" + hashlib.sha256(("flobench-sheet:" + item_id).encode("utf-8")).hexdigest()[:10]


def estimate_tokens(text: Optional[str]) -> int:
    return math.ceil(len(text or "") / 4)


# ------------------------------------------------------------------ export

def export_sheets(items: list[Item], out_dir: Path, *, batch_size: int = 64, default_max_tokens: int = 800) -> dict:
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    by_task: dict[str, list[Item]] = {}
    for it in items:
        by_task.setdefault(it.task_type, []).append(it)
    manifest: dict[str, Any] = {
        "note": "Maps answer-sheet ids to item ids. Do NOT give this file to answerers.",
        "created_at": now_iso(),
        "batch_size": batch_size,
        "answer_format": '{"id": "<sheet id>", "answer": "<the full answer text>"} one per line',
        "batches": {},
    }
    for task, task_items in sorted(by_task.items()):
        # Order by opaque id: mixes difficulties and case classes inside each batch.
        ordered = sorted(task_items, key=lambda i: sheet_id(i.id))
        for b, start in enumerate(range(0, len(ordered), batch_size), start=1):
            chunk = ordered[start:start + batch_size]
            name = f"{task}_{b}.jsonl"
            with (out_dir / name).open("w", encoding="utf-8", newline="\n") as fh:
                for it in chunk:
                    line = {
                        "id": sheet_id(it.id),
                        "system": it.system,
                        "prompt": it.prompt,
                        "max_tokens": it.max_tokens or default_max_tokens,
                    }
                    assert tuple(line) == SHEET_KEYS
                    fh.write(json.dumps(line, ensure_ascii=False) + "\n")
            manifest["batches"][name] = [{"sheet_id": sheet_id(it.id), "item_id": it.id} for it in chunk]
    (out_dir / MANIFEST).write_text(json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8")
    return manifest


def cli_export(args: Any) -> int:
    settings = load_settings()
    loaded = load_items(items_dir=args.items)
    if loaded.problems:
        print(f"warning: {len(loaded.problems)} item problem(s); those items are not exported", file=sys.stderr)
    items = select([li.item for li in loaded.items], tasks=args.tasks, split=args.split)
    if not items:
        print("no items selected", file=sys.stderr)
        return 1
    if args.batch_size < 1:
        print("--batch-size must be >= 1", file=sys.stderr)
        return 2
    manifest = export_sheets(items, args.out, batch_size=args.batch_size, default_max_tokens=settings.default_max_tokens)
    print(f"exported {len(items)} item(s) into {len(manifest['batches'])} batch file(s) in {args.out}")
    print(f"{MANIFEST} maps sheet ids to item ids: keep it away from answerers")
    return 0


# ------------------------------------------------------------------ import

class LeakError(ValueError):
    pass


def answer_files(paths: Iterable[Path]) -> list[Path]:
    out: list[Path] = []
    for p in paths:
        p = Path(p)
        if p.is_dir():
            out.extend(sorted(f for f in p.glob("*.jsonl")))
        else:
            out.append(p)
    return out


def read_answers(files: list[Path]) -> tuple[list[tuple[str, Any, str]], list[str]]:
    """[(id, answer, where)], problems. Raises LeakError if any line carries grading keys."""
    answers, problems = [], []
    for f in files:
        try:
            text = f.read_text(encoding="utf-8-sig")
        except (OSError, UnicodeDecodeError) as exc:
            problems.append(f"{f}: cannot read: {exc}")
            continue
        for n, line in enumerate(text.splitlines(), start=1):
            if not line.strip():
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError as exc:
                problems.append(f"{f}:{n}: invalid JSON: {exc.msg}")
                continue
            if not isinstance(rec, dict):
                problems.append(f"{f}:{n}: not a JSON object")
                continue
            leaked = LEAK_KEYS & set(rec)
            if leaked:
                raise LeakError(
                    f"{f}:{n}: answer line has key(s) {sorted(leaked)}: the answerer may have seen the "
                    f"answer key. Refusing to import anything."
                )
            if "id" not in rec or "answer" not in rec:
                problems.append(f"{f}:{n}: needs 'id' and 'answer'")
                continue
            answers.append((str(rec["id"]), rec["answer"], f"{f}:{n}"))
    return answers, problems


def _load_manifest_ids(paths: Iterable[Path], manifest: Optional[Path]) -> Optional[list[str]]:
    cands = [Path(manifest)] if manifest else []
    for p in paths:
        p = Path(p)
        cands.append((p if p.is_dir() else p.parent) / MANIFEST)
    for c in cands:
        if c.is_file():
            data = json.loads(c.read_text(encoding="utf-8"))
            return [e["item_id"] for batch in data.get("batches", {}).values() for e in batch]
    return None


def import_answers(
    *,
    model: str,
    answer_paths: list[Path],
    run_dir: Path,
    items: list[Item],
    settings: Settings,
    version: str = "",
    manifest: Optional[Path] = None,
    judge_client: Optional[LiteLLMClient] = None,
    workers: int = 4,
    repeat: int = 0,
    out=None,
) -> dict[str, Any]:
    out = out or sys.stdout
    files = answer_files(answer_paths)
    files = [f for f in files if f.name != MANIFEST]
    if not files:
        raise ValueError("no answer files found")
    answers, problems = read_answers(files)  # may raise LeakError before anything is written
    by_item = {it.id: it for it in items}
    by_sheet = {sheet_id(it.id): it for it in items}

    got: dict[str, tuple[Any, str]] = {}
    unknown, dupes = [], []
    for aid, ans, where in answers:
        item = by_item.get(aid) or by_sheet.get(aid)
        if item is None:
            unknown.append(f"{where}: unknown id {aid!r}")
            continue
        if item.id in got:
            dupes.append(f"{where}: duplicate answer for {aid!r} (first at {got[item.id][1]}); first one kept")
            continue
        got[item.id] = (ans, where)

    expected_ids = _load_manifest_ids(answer_paths, manifest)
    if expected_ids is None:
        tasks = {by_item[i].task_type for i in got}
        expected_ids = [it.id for it in items if it.task_type in tasks]
        basis = f"all items of the answered task(s) {sorted(tasks)} (no {MANIFEST} found)"
    else:
        basis = MANIFEST
    expected = [by_item[i] for i in expected_ids if i in by_item]
    extra = [i for i in got if i not in set(expected_ids)]
    if extra:
        unknown.extend(f"answer for {i} is not in the expected set ({basis}); graded anyway" for i in extra)
        expected.extend(by_item[i] for i in extra)

    judge_fn = judge_client.judge if judge_client is not None else None

    def work(item: Item) -> dict:
        chat = ChatResult(model_version=version, attempts=0)
        if item.id not in got:
            verdict = Verdict.fail("no answer")
            rec = make_record(item=item, model=model, repeat=repeat, chat=chat, verdict=verdict,
                              source="offline", tokens_estimated=True)
            rec.update({"tokens_in": estimate_tokens((item.system or "") + item.prompt), "tokens_out": 0,
                        "missing_answer": True})
            return rec
        ans, where = got[item.id]
        if not isinstance(ans, str):
            verdict = Verdict.fail("answer is not text")
            text = None
        else:
            text = ans
            ctx = GradeContext(
                model=model, prompt=item.prompt, system=item.system,
                judge_model=settings.judge_model if judge_fn else "",
                judge=judge_fn,
                code_timeout_s=settings.code_timeout_s, code_memory_mb=settings.code_memory_mb,
            )
            verdict = grade(item.grader, text, ctx)
            if judge_fn is None and verdict.error and contains_judge(item.grader):
                verdict = Verdict.err("judge disabled for this import (no judge client)")
        chat.text = text
        rec = make_record(item=item, model=model, repeat=repeat, chat=chat, verdict=verdict,
                          source="offline", tokens_estimated=True)
        rec.update({
            "tokens_in": estimate_tokens((item.system or "") + item.prompt),
            "tokens_out": estimate_tokens(text),
            "missing_answer": False,
            "answer_source": where,
        })
        return rec

    writer = ResultWriter(run_dir)
    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        records = list(pool.map(work, expected))
    for rec in records:
        writer.append(rec)

    summary = {
        "graded": sum(1 for r in records if not r.get("missing_answer")),
        "missing": sum(1 for r in records if r.get("missing_answer")),
        "passed": sum(1 for r in records if r["passed"]),
        "grader_errors": sum(1 for r in records if r["grader_error"]),
        "unknown": unknown,
        "duplicates": dupes,
        "problems": problems,
        "expected_basis": basis,
    }
    _write_offline_meta(Path(run_dir), model, version, summary)
    return summary


def _write_offline_meta(run_dir: Path, model: str, version: str, summary: dict) -> None:
    path = run_dir / RUN_META_FILE
    meta: dict[str, Any] = {}
    if path.exists():
        try:
            meta = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            meta = {}
    meta.setdefault("created_at", now_iso())
    meta["updated_at"] = now_iso()
    meta["source"] = "offline" if meta.get("source", "offline") == "offline" else "mixed"
    imports = meta.setdefault("imports", [])
    imports.append({
        "model": model, "version": version, "at": now_iso(),
        **{k: (len(v) if isinstance(v, list) else v) for k, v in summary.items()},
    })
    meta["models"] = sorted(set(meta.get("models", [])) | {model})
    path.write_text(json.dumps(meta, indent=2), encoding="utf-8")


def cli_import(args: Any) -> int:
    settings = load_settings(litellm_base_url=args.base_url, judge_model=args.judge_model)
    loaded = load_items(items_dir=args.items)
    items = [li.item for li in loaded.items]
    if loaded.problems:
        print(f"warning: {len(loaded.problems)} item problem(s); answers to those items count as unknown", file=sys.stderr)
    judge_client = None
    need_judge = any(contains_judge(it.grader) for it in items)
    if need_judge and settings.judge_model and settings.api_key():
        judge_client = LiteLLMClient(settings)
    elif need_judge:
        print("note: judge items will be grader errors: no judge model or no proxy key "
              f"(${settings.api_key_env}) is set", file=sys.stderr)
    try:
        summary = import_answers(
            model=args.model, answer_paths=args.answers, run_dir=args.out, items=items,
            settings=settings, version=args.version, judge_client=judge_client, workers=args.workers,
            manifest=args.manifest, repeat=args.repeat,
        )
    except LeakError as exc:
        print(f"REFUSED: {exc}", file=sys.stderr)
        return 3
    except (ValueError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    finally:
        if judge_client is not None:
            judge_client.close()
    for line in summary["problems"] + summary["unknown"] + summary["duplicates"]:
        print(f"warning: {line}", file=sys.stderr)
    print(f"{args.model}: graded {summary['graded']}, missing {summary['missing']} (counted as failures), "
          f"passed {summary['passed']}, grader errors {summary['grader_errors']}; "
          f"unknown {len(summary['unknown'])}, duplicates {len(summary['duplicates'])}; "
          f"expected set: {summary['expected_basis']} -> {Path(args.out) / 'results.jsonl'}")
    return 0
