"""Live runner: call each model on each item through LiteLLM, grade, append to results.jsonl.

One line per (model, item, repeat). Resumable: finished keys are skipped. The budget
(`--max-usd`) counts every cost recorded in the run directory (model calls and judge
calls, including earlier sessions of the same run), so a resumed run never spends more
than the cap in total; raise the cap to continue.
"""
from __future__ import annotations

import json
import sys
import threading

from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Optional, TextIO

from flobench import RUNS_DIR
from flobench.config import Settings, load_settings
from flobench.graders import GradeContext, contains_judge, grade, grader_label, same_model
from flobench.items import Item, load_items, select
from flobench.llm import ChatResult, LiteLLMClient

RESULTS_FILE = "results.jsonl"
RUN_META_FILE = "run.json"


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def result_key(rec: dict) -> tuple[str, str, int]:
    return (str(rec.get("model")), str(rec.get("item_id")), int(rec.get("repeat", 0)))


def read_results(run_dir: Path) -> list[dict]:
    """All result lines (unparseable lines are skipped with a warning on stderr)."""
    path = Path(run_dir) / RESULTS_FILE
    if not path.exists():
        return []
    out = []
    with path.open(encoding="utf-8") as fh:
        for n, line in enumerate(fh, start=1):
            if not line.strip():
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                print(f"warning: {path}:{n}: unparseable result line skipped", file=sys.stderr)
                continue
            if isinstance(rec, dict):
                out.append(rec)
    return out


def latest_results(records: Iterable[dict]) -> dict[tuple[str, str, int], dict]:
    """The last line per (model, item, repeat): a retried result replaces the earlier one."""
    latest: dict[tuple[str, str, int], dict] = {}
    for rec in records:
        latest[result_key(rec)] = rec
    return latest


def total_cost(records: Iterable[dict]) -> float:
    return sum(float(r.get("cost_usd") or 0.0) + float(r.get("judge_cost_usd") or 0.0) for r in records)


def build_messages(item: Item) -> list[dict[str, str]]:
    messages = []
    if item.system:
        messages.append({"role": "system", "content": item.system})
    messages.append({"role": "user", "content": item.prompt})
    return messages


def make_record(
    *,
    item: Item,
    model: str,
    repeat: int,
    chat: ChatResult,
    verdict: Any,
    source: str = "live",
    tokens_estimated: bool = False,
) -> dict[str, Any]:
    passed = bool(verdict.passed) and not chat.error
    return {
        "source": source,
        "model": model,
        "model_version": chat.model_version,
        "item_id": item.id,
        "task_type": item.task_type,
        "difficulty": item.difficulty,
        "case_class": item.case_class,
        "edge_kind": item.edge_kind,
        "split": item.split,
        "repeat": repeat,
        "item_hash": item.content_hash(),
        "grader": grader_label(item.grader),
        "passed": passed,
        "reason": verdict.reason if not chat.error else f"request failed: {chat.error}",
        "grader_error": bool(getattr(verdict, "error", False)) and not chat.error,
        "judge_detail": getattr(verdict, "detail", None) or None,
        "response": chat.text,
        "tokens_in": chat.tokens_in,
        "tokens_out": chat.tokens_out,
        "tokens_estimated": tokens_estimated,
        "cost_usd": chat.cost_usd,
        "judge_cost_usd": float(getattr(verdict, "cost_usd", 0.0) or 0.0),
        "latency_ms": chat.latency_ms,
        "http_status": chat.http_status,
        "finish_reason": chat.finish_reason,
        "error": chat.error,
        "attempts": chat.attempts,
        "ts": now_iso(),
    }


class ResultWriter:
    def __init__(self, run_dir: Path) -> None:
        self.path = Path(run_dir) / RESULTS_FILE
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()

    def append(self, rec: dict) -> None:
        line = json.dumps(rec, ensure_ascii=False)
        with self._lock:
            with self.path.open("a", encoding="utf-8", newline="\n") as fh:
                fh.write(line + "\n")
                fh.flush()


@dataclass
class RunSummary:
    planned: int = 0
    skipped_done: int = 0
    attempted: int = 0
    passed: int = 0
    errors: int = 0
    grader_errors: int = 0
    not_run_budget: int = 0
    spent_usd: float = 0.0
    cost_unknown: int = 0
    stopped_on_budget: bool = False
    per_model: Counter = field(default_factory=Counter)


class Runner:
    def __init__(
        self,
        settings: Settings,
        client: LiteLLMClient,
        run_dir: Path,
        *,
        max_usd: Optional[float] = None,
        concurrency: int = 4,
        retry_errors: bool = False,
        out: Optional[TextIO] = None,
    ) -> None:
        self.settings = settings
        self.client = client
        self.run_dir = Path(run_dir)
        self.max_usd = max_usd
        self.concurrency = max(1, concurrency)
        self.retry_errors = retry_errors  # redo results that ended in a request error or a grader error
        self.out = out or sys.stdout
        self.writer = ResultWriter(self.run_dir)
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._print_lock = threading.Lock()

    def _say(self, msg: str) -> None:
        with self._print_lock:
            print(msg, file=self.out, flush=True)

    def pending(self, items: list[Item], models: list[str], repeats: int) -> tuple[list[tuple[str, Item, int]], int]:
        latest = latest_results(read_results(self.run_dir))
        todo, done = [], 0
        for item in items:
            for model in models:
                for rep in range(repeats):
                    rec = latest.get((model, item.id, rep))
                    errored = bool(rec and (rec.get("error") or rec.get("grader_error")))
                    if rec is not None and not (self.retry_errors and errored):
                        done += 1
                        continue
                    todo.append((model, item, rep))
        return todo, done

    def run(self, items: list[Item], models: list[str], repeats: int = 1) -> RunSummary:
        summary = RunSummary()
        prior = read_results(self.run_dir)
        summary.spent_usd = total_cost(prior)
        todo, summary.skipped_done = self.pending(items, models, repeats)
        summary.planned = len(todo) + summary.skipped_done
        self._write_meta(models, items, repeats, status="running", summary=summary)
        if self.max_usd is not None and summary.spent_usd >= self.max_usd:
            summary.stopped_on_budget = True
            summary.not_run_budget = len(todo)
            self._say(f"budget already reached: ${summary.spent_usd:.4f} >= ${self.max_usd:.4f}; nothing run")
            self._write_meta(models, items, repeats, status="stopped_budget", summary=summary)
            return summary
        self._say(f"{len(todo)} call(s) to make, {summary.skipped_done} already done; results -> {self.writer.path}")
        total = len(todo)
        counter = {"n": 0}
        warned_cost = {"done": False}

        def work(task: tuple[str, Item, int]) -> None:
            model, item, rep = task
            if self._stop.is_set():
                with self._lock:
                    summary.not_run_budget += 1
                return
            chat = self.client.chat(
                model,
                build_messages(item),
                max_tokens=item.max_tokens or self.settings.default_max_tokens,
            )
            if chat.error:
                from flobench.graders import Verdict

                verdict = Verdict.fail("request failed")
            else:
                ctx = GradeContext(
                    model=model,
                    prompt=item.prompt,
                    system=item.system,
                    judge_model=self.settings.judge_model,
                    judge=self.client.judge,
                    code_timeout_s=self.settings.code_timeout_s,
                    code_memory_mb=self.settings.code_memory_mb,
                )
                verdict = grade(item.grader, chat.text, ctx)
            rec = make_record(item=item, model=model, repeat=rep, chat=chat, verdict=verdict)
            self.writer.append(rec)
            with self._lock:
                counter["n"] += 1
                summary.attempted += 1
                summary.per_model[model] += 1
                summary.passed += rec["passed"]
                summary.errors += bool(rec["error"])
                summary.grader_errors += rec["grader_error"]
                if rec["cost_usd"] is None and not rec["error"]:
                    summary.cost_unknown += 1
                summary.spent_usd += float(rec["cost_usd"] or 0.0) + rec["judge_cost_usd"]
                n, spent = counter["n"], summary.spent_usd
                if self.max_usd is not None and spent >= self.max_usd and not self._stop.is_set():
                    self._stop.set()
                    summary.stopped_on_budget = True
                    self._say(f"budget reached (${spent:.4f} >= ${self.max_usd:.4f}): stopping after in-flight calls")
                if (self.max_usd is not None and rec["cost_usd"] is None and not rec["error"]
                        and not warned_cost["done"]):
                    warned_cost["done"] = True
                    self._say("WARNING: no x-litellm-response-cost header: the budget cannot see this spend")
            status = "ERROR" if rec["error"] else ("GERR" if rec["grader_error"] else ("pass" if rec["passed"] else "fail"))
            cost = "?" if rec["cost_usd"] is None else f"${rec['cost_usd']:.5f}"
            self._say(f"[{n}/{total}] {model} {item.id} r{rep} {status} {rec['latency_ms'] or 0}ms {cost} :: {rec['reason'][:90]}")

        pool = ThreadPoolExecutor(max_workers=self.concurrency)
        try:
            list(pool.map(work, todo))
        except KeyboardInterrupt:
            self._stop.set()
            pool.shutdown(wait=False, cancel_futures=True)
            self._say("interrupted: finished results are saved; run the same command again to resume")
            self._write_meta(models, items, repeats, status="interrupted", summary=summary)
            raise
        finally:
            pool.shutdown(wait=True)
        status = "stopped_budget" if summary.stopped_on_budget else "complete"
        self._write_meta(models, items, repeats, status=status, summary=summary)
        return summary

    def _write_meta(self, models: list[str], items: list[Item], repeats: int, *, status: str, summary: RunSummary) -> None:
        path = self.run_dir / RUN_META_FILE
        meta: dict[str, Any] = {}
        if path.exists():
            try:
                meta = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                meta = {}
        meta.setdefault("created_at", now_iso())
        meta.update(
            {
                "updated_at": now_iso(),
                "status": status,
                "source": "live",
                "models": sorted(set(meta.get("models", [])) | set(models)),
                "n_items_selected": len(items),
                "repeats": repeats,
                "max_usd": self.max_usd,
                "spent_usd": round(summary.spent_usd, 6),
                "litellm_base_url": self.settings.litellm_base_url,
                "judge_model": self.settings.judge_model,
                "temperature": self.settings.temperature,
            }
        )
        self.run_dir.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(meta, indent=2), encoding="utf-8")


# ------------------------------------------------------------------ dry run / estimate

def probe_items(items: list[Item], k: int = 3) -> list[Item]:
    """k items spread across the selection (different tasks where possible)."""
    if len(items) <= k:
        return list(items)
    by_task: dict[str, list[Item]] = {}
    for it in items:
        by_task.setdefault(it.task_type, []).append(it)
    picked: list[Item] = []
    tasks = sorted(by_task)
    i = 0
    while len(picked) < k:
        bucket = by_task[tasks[i % len(tasks)]]
        idx = i // len(tasks)
        if idx < len(bucket):
            picked.append(bucket[idx])
        i += 1
    return picked


def estimate_run(settings: Settings, client: LiteLLMClient, items: list[Item], models: list[str], repeats: int,
            out: TextIO, run_dir: Optional[Path] = None) -> dict[str, Any]:
    cells = Counter((it.task_type, it.difficulty) for it in items)
    print(f"plan: {len(items)} item(s) x {len(models)} model(s) x {repeats} repeat(s) = "
          f"{len(items) * len(models) * repeats} call(s)", file=out)
    for (task, diff), n in sorted(cells.items()):
        print(f"  {task:16} {diff:5} {n:4} item(s)", file=out)
    n_judge = sum(1 for it in items if contains_judge(it.grader))
    if n_judge:
        print(f"  {n_judge} item(s) use the judge ({settings.judge_model or 'NOT SET'}); judge calls add cost", file=out)
    remaining = None
    if run_dir is not None:
        r = Runner(settings, client, run_dir, out=out)
        todo, done = r.pending(items, models, repeats)
        remaining = len(todo)
        print(f"  {done} already done in {run_dir}, {remaining} to go", file=out)
    estimate: dict[str, Any] = {"models": {}}
    total_usd, unknown = 0.0, []
    for model in models:
        probes = probe_items(items)
        costs, toks = [], []
        for it in probes:
            res = client.chat(model, build_messages(it), max_tokens=it.max_tokens or settings.default_max_tokens)
            if res.error:
                print(f"  probe {model} {it.id}: ERROR {res.error[:120]}", file=out)
                continue
            if res.cost_usd is not None:
                costs.append(res.cost_usd)
            toks.append((res.tokens_in or 0) + (res.tokens_out or 0))
        n_calls = len(items) * repeats
        if costs:
            per = sum(costs) / len(costs)
            est = per * n_calls
            total_usd += est
            print(f"  {model}: ~${per:.5f}/call from {len(costs)} probe(s) -> ~${est:.2f} for {n_calls} call(s)", file=out)
        else:
            unknown.append(model)
            avg_tok = (sum(toks) / len(toks)) if toks else 0
            print(f"  {model}: cost unknown (no cost header); ~{avg_tok:.0f} tokens/call", file=out)
        estimate["models"][model] = {"probe_costs": costs, "calls": n_calls}
    print(f"estimated total: ~${total_usd:.2f} (+ probes, + judge calls)"
          + (f"; unknown for {', '.join(unknown)}" if unknown else ""), file=out)
    print("estimates come from 3 probe calls per model; real answers vary in length", file=out)
    estimate["total_usd"] = total_usd
    return estimate


# ------------------------------------------------------------------ CLI glue

def cli_run(args: Any, *, dry_run: bool) -> int:
    settings = load_settings(litellm_base_url=args.base_url, judge_model=args.judge_model)
    loaded = load_items(items_dir=args.items)
    if loaded.problems:
        print(f"warning: {len(loaded.problems)} item problem(s); those items are skipped "
              f"(run `python -m flobench validate`)", file=sys.stderr)
    items = select(
        [li.item for li in loaded.items],
        tasks=args.tasks, difficulties=args.difficulties, split=args.split, limit=args.limit,
    )
    if not items:
        print("no items selected", file=sys.stderr)
        return 1
    if args.repeats < 1:
        print("--repeats must be >= 1", file=sys.stderr)
        return 2
    if any(contains_judge(it.grader) for it in items):
        clash = [m for m in args.models if same_model(m, settings.judge_model)]
        if clash:
            print(f"warning: judge model {settings.judge_model} is also under test ({', '.join(clash)}): "
                  f"its judge items will be grader errors, not passes", file=sys.stderr)
        if not settings.judge_model:
            print("warning: no judge model configured: judge items will be grader errors", file=sys.stderr)
    key_state = "set" if settings.api_key() else "NOT SET"
    print(f"LiteLLM: {settings.litellm_base_url} (key from ${settings.api_key_env}: {key_state})")
    run_dir = args.out or (RUNS_DIR / datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S"))
    with LiteLLMClient(settings) as client:
        if dry_run:
            estimate_run(settings, client, items, args.models, args.repeats, sys.stdout,
                 run_dir if Path(run_dir).exists() else None)
            return 0
        runner = Runner(settings, client, Path(run_dir), max_usd=args.max_usd,
                        concurrency=args.concurrency, retry_errors=args.retry_errors)
        summary = runner.run(items, args.models, args.repeats)
    print(
        f"done: {summary.attempted} call(s), {summary.passed} passed, {summary.errors} request error(s), "
        f"{summary.grader_errors} grader error(s), spent ${summary.spent_usd:.4f}"
        + (f", {summary.not_run_budget} not run (budget)" if summary.not_run_budget else "")
        + (f"; {summary.cost_unknown} call(s) without a cost header" if summary.cost_unknown else "")
    )
    print(f"next: python -m flobench scores --run {run_dir}")
    return 0
