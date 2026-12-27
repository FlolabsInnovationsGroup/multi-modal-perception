"""python -m floorch "<task>" [--mode normal] [--max-subtasks 8] [--budget-usd 0.05]"""
from __future__ import annotations

import argparse
import asyncio
import sys
from datetime import datetime

from .client import DEFAULT_URL, FloRouterClient
from .contracts import Session
from .orchestrator import orchestrate


def _print_plan(plan) -> None:
    print(f"\nPLAN ({plan.source}{': ' + plan.note if plan.note else ''})")
    for fact in plan.facts:
        print(f"  fact: {fact}")
    for s in plan.subtasks:
        deps = f" after {', '.join(s.depends_on)}" if s.depends_on else ""
        label = f"{s.task_type}/{s.difficulty}" if s.task_type else "classifier decides"
        print(f"  {s.id:<4} [{label}]{deps}  {s.title}")


def _on_event(kind, payload) -> None:
    if kind == "plan":
        _print_plan(payload)
        print("\nAGENTS")
    elif kind == "checks":
        for c in payload:
            print(f"\nCHECK ({c.kind}{', after repair' if c.round else ''}): {'passed' if c.passed else 'FAILED'}")
    elif kind == "end" and payload.status:
        r = payload
        cost = f"${r.cost_usd:.6f}"
        print(f"  {r.id:<4} {r.status:<11} {r.model or '-':<36} {r.tokens_in + r.tokens_out:>6} tok  {cost:>10}"
              f"  {r.latency_ms / 1000:5.1f}s  tries={len(r.attempts)}")
        if r.why:
            print(f"       why: {r.why}")


async def _main(args) -> int:
    client = FloRouterClient(args.url)
    try:
        result = await orchestrate(
            args.task, client, mode=args.mode, max_subtasks=args.max_subtasks, budget_usd=args.budget_usd,
            max_parallel=args.max_parallel, max_tokens=args.max_tokens, on_event=_on_event,
            verify=not args.no_verify, today=Session(None, now=datetime.now()).today,
        )
    finally:
        await client.close()
    for c in result.manager_calls:
        print(f"\nmanager:    {c.model} ({c.task_type}/{c.difficulty}, eco) {c.tokens_in + c.tokens_out} tok"
              f" ${c.cost_usd or 0:.6f}{'  ERROR ' + c.error if c.error else ''}")
    if result.review_call:
        c = result.review_call
        print(f"integrator: {c.model} ({c.task_type}/{c.difficulty}, eco) {c.tokens_in + c.tokens_out} tok"
              f" ${c.cost_usd or 0:.6f}")
    print(f"\nTOTAL: {result.total_tokens} tokens, ${result.total_cost_usd:.6f}, {result.seconds:.1f}s")
    if result.run_dir:
        print(f"saved: {result.run_dir}")
    print("\n" + "=" * 72 + "\n" + result.answer)
    return 0 if all(r.status == "done" for r in result.records.values()) else 1


def main() -> int:
    p = argparse.ArgumentParser(prog="floorch", description="Split a task across agents routed by FloRouter.")
    p.add_argument("task")
    p.add_argument("--mode", default="normal", help="worker routing mode: eco, normal (balanced) or max")
    p.add_argument("--max-subtasks", type=int, default=8)
    p.add_argument("--budget-usd", type=float, default=None, help="stop starting new subtasks once spent")
    p.add_argument("--max-parallel", type=int, default=4)
    p.add_argument("--max-tokens", type=int, default=4000, help="output cap per agent call")
    p.add_argument("--no-verify", action="store_true",
                   help="do not run the produced Python code and tests (they run locally, in a temp folder)")
    p.add_argument("--url", default=DEFAULT_URL)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    return asyncio.run(_main(p.parse_args()))


if __name__ == "__main__":
    sys.exit(main())
