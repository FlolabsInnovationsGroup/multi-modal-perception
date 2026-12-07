"""FloBench command line. `python -m flobench <command> --help` for details."""
from __future__ import annotations

import argparse
import sys
from pathlib import Path


def _csv(value: str) -> list[str]:
    return [v.strip() for v in value.split(",") if v.strip()]


def _add_selection(p: argparse.ArgumentParser) -> None:
    p.add_argument("--items", type=Path, default=None, help="items directory (default flobench/items)")
    p.add_argument("--tasks", type=_csv, default=None, help="comma-separated task types")
    p.add_argument("--difficulties", type=_csv, default=None, help="easy,hard")
    p.add_argument("--split", choices=("dev", "heldout", "all"), default="all")
    p.add_argument("--limit", type=int, default=None, help="at most N items per (task, difficulty) cell")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m flobench", description="FloBench: benchmark LLMs via LiteLLM.")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("validate", help="check item files: schema, ids, vocab, grader self-test")
    p.add_argument("paths", nargs="*", type=Path, help="item files or dirs (default: flobench/items/*.jsonl)")
    p.add_argument("--items", type=Path, default=None, help="items directory when no paths are given")
    p.add_argument("--workers", type=int, default=8)

    for name, helptext in (("run", "run models over items"), ("estimate", "plan + cost estimate (same as run --dry-run)")):
        p = sub.add_parser(name, help=helptext)
        p.add_argument("--models", type=_csv, required=True, help="comma-separated LiteLLM model names")
        _add_selection(p)
        p.add_argument("--max-usd", type=float, default=None, help="stop when the run's total cost reaches this")
        p.add_argument("--concurrency", type=int, default=4)
        p.add_argument("--repeats", type=int, default=1)
        p.add_argument("--out", type=Path, default=None, help="run directory (default flobench/runs/<timestamp>)")
        p.add_argument("--retry-errors", action="store_true", help="on resume, redo results that ended in a request or grader error")
        p.add_argument("--base-url", default=None, help="override the LiteLLM base URL")
        p.add_argument("--judge-model", default=None, help="override the judge model")
        if name == "run":
            p.add_argument("--dry-run", action="store_true", help="print the plan and a cost estimate from a 3-item probe")

    p = sub.add_parser("scores", help="write score_table.json and cells.json for a run")
    p.add_argument("--run", type=Path, required=True)
    p.add_argument("--min-items", type=int, default=30)
    p.add_argument("--prices", type=Path, default=None, help="prices.yaml for offline runs (usd per million tokens)")

    p = sub.add_parser("report", help="print a plain-text report for a run")
    p.add_argument("--run", type=Path, required=True)
    p.add_argument("--bar", type=float, default=0.85, help="quality bar for the cheapest-model preview (FloRouter default 0.85)")
    p.add_argument("--top", type=int, default=10)
    p.add_argument("--prices", type=Path, default=None)

    p = sub.add_parser("export", help="write answer sheets (prompts only) for offline answering")
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--items", type=Path, default=None)
    p.add_argument("--tasks", type=_csv, default=None)
    p.add_argument("--split", choices=("dev", "heldout", "all"), default="all")
    p.add_argument("--batch-size", type=int, default=64)

    p = sub.add_parser("import", help="grade offline answers into a run's results.jsonl")
    p.add_argument("--model", required=True)
    p.add_argument("--answers", type=Path, nargs="+", required=True, help="answer files or directories")
    p.add_argument("--out", type=Path, required=True, help="run directory")
    p.add_argument("--version", default="", help="model version string to record")
    p.add_argument("--items", type=Path, default=None)
    p.add_argument("--judge-model", default=None)
    p.add_argument("--base-url", default=None)
    p.add_argument("--workers", type=int, default=4)
    p.add_argument("--manifest", type=Path, default=None,
                   help="MANIFEST.json from export (default: looked for next to the answers)")
    p.add_argument("--repeat", type=int, default=0, help="repeat index to record (for several answer sets)")

    p = sub.add_parser("generate", help="generate hard items with computed answers (flobench/gen)")
    p.add_argument("--out", type=Path, default=Path("flobench/items_hard"))
    p.add_argument("--seed", default="2026", help="same seed, same items")
    p.add_argument("--per-level", type=int, default=6, help="items per generator per level")
    p.add_argument("--per-cell", type=int, default=None,
                   help="items per (task, level) cell, shared between generators (replaces --per-level)")
    p.add_argument("--levels", type=lambda v: [int(x) for x in _csv(v)], default=None, help="e.g. 1,2,3 (default 1-5)")
    p.add_argument("--tasks", type=_csv, default=None)
    p.add_argument("--generators", type=_csv, default=None, help="generator names, e.g. reasoning.ledger")
    p.add_argument("--list", action="store_true", help="list generators and exit")
    return parser


def main(argv: list[str] | None = None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
    except (AttributeError, ValueError):
        pass
    args = build_parser().parse_args(argv)
    if args.command == "validate":
        from flobench.validate import run_validate

        return run_validate(args.paths or None, args.items, workers=args.workers)
    if args.command in ("run", "estimate"):
        from flobench.runner import cli_run

        return cli_run(args, dry_run=args.command == "estimate" or getattr(args, "dry_run", False))
    if args.command == "scores":
        from flobench.scores import cli_scores

        return cli_scores(args)
    if args.command == "report":
        from flobench.report import cli_report

        return cli_report(args)
    if args.command == "export":
        from flobench.offline import cli_export

        return cli_export(args)
    if args.command == "import":
        from flobench.offline import cli_import

        return cli_import(args)
    if args.command == "generate":
        from flobench.gen import cli_generate

        return cli_generate(args)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
