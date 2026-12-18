"""`python -m flobench report --run <dir>`: a plain-text look at a run's cells."""
from __future__ import annotations

import sys
from collections import defaultdict
from pathlib import Path
from typing import Any, Optional, TextIO

from flobench.runner import latest_results, read_results
from flobench.scores import compute_cells, load_prices


def _pct(x: Optional[float]) -> str:
    return "  -  " if x is None else f"{x * 100:5.1f}"


def _ci(block: dict) -> str:
    ci = block.get("ci95")
    return "      -      " if not ci else f"[{ci[0] * 100:4.1f},{ci[1] * 100:5.1f}]"


def _cost(c: dict) -> Optional[float]:
    if c.get("cost_per_request_usd") is not None:
        return c["cost_per_request_usd"]
    return c.get("estimated_cost_per_request_usd")


def render_report(cells: list[dict], *, bar: float = 0.8, top: int = 10) -> str:
    lines: list[str] = []
    add = lines.append
    if not cells:
        return "no results\n"
    add(f"{len(cells)} cell(s) (model x task x difficulty); pass rates in %, 95% Wilson intervals")
    add("")
    add("ALL CELLS")
    add(f"{'model':28} {'task':16} {'diff':5} {'n':>4} {'pooled':>6} {'interval':>13} {'typ':>6} {'edge':>6} {'err':>4} {'$/req':>10}")
    for c in sorted(cells, key=lambda c: (c["task_type"], c["difficulty"], c["model"])):
        cost = _cost(c)
        add(f"{c['model'][:28]:28} {c['task_type'][:16]:16} {c['difficulty']:5} {c['n_items']:4d} "
            f"{_pct(c['pooled']['pass_rate']):>6} {_ci(c['pooled']):>13} {_pct(c['typical']['pass_rate']):>6} "
            f"{_pct(c['edge']['pass_rate']):>6} {c['errors']['request'] + c['errors']['grader']:4d} "
            f"{'unknown' if cost is None else f'{cost:.6f}':>10}")
    add("")
    add(f"FEWEST ITEMS (top {top})")
    for c in sorted(cells, key=lambda c: (c["n_items"], c["model"]))[:top]:
        add(f"  n={c['n_items']:4d}  {c['model']} {c['task_type']}/{c['difficulty']}")
    add("")
    add(f"WIDEST INTERVALS (top {top})")

    def width(c: dict) -> float:
        ci = c["pooled"].get("ci95")
        return (ci[1] - ci[0]) if ci else 1.0

    for c in sorted(cells, key=lambda c: -width(c))[:top]:
        add(f"  +/-{width(c) * 50:4.1f} pts  {c['model']} {c['task_type']}/{c['difficulty']} {_ci(c['pooled'])}")
    add("")
    add("CLEAR DIFFERENCES (non-overlapping intervals)")
    by_cell: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for c in cells:
        by_cell[(c["task_type"], c["difficulty"])].append(c)
    found = False
    for (task, diff), group in sorted(by_cell.items()):
        for a in group:
            for b in group:
                ca, cb = a["pooled"].get("ci95"), b["pooled"].get("ci95")
                if ca and cb and ca[0] > cb[1]:
                    found = True
                    add(f"  {task}/{diff}: {a['model']} {_pct(a['pooled']['pass_rate'])} > "
                        f"{b['model']} {_pct(b['pooled']['pass_rate'])}")
    if not found:
        add("  none: no pair of models differs by more than their intervals")
    add("")
    add(f"CHEAPEST MODEL CLEARING THE BAR ({bar * 100:.0f}% pooled pass rate) - a preview of routing")
    for (task, diff), group in sorted(by_cell.items()):
        ok = [c for c in group if (c["pooled"]["pass_rate"] or 0) >= bar]
        if not ok:
            best = max(group, key=lambda c: c["pooled"]["pass_rate"] or 0)
            add(f"  {task:16} {diff:5} none clears; best {best['model']} {_pct(best['pooled']['pass_rate'])}")
            continue
        priced = [c for c in ok if _cost(c) is not None]
        if priced:
            pick = min(priced, key=lambda c: (_cost(c), -(c["pooled"]["pass_rate"] or 0)))
            note = f"${_cost(pick):.6f}/req"
        else:
            pick = max(ok, key=lambda c: c["pooled"]["pass_rate"] or 0)
            note = "cost unknown (best pass rate shown)"
        thin = " (thin cell)" if pick["n_items"] < 30 else ""
        add(f"  {task:16} {diff:5} {pick['model']} {_pct(pick['pooled']['pass_rate'])} {note}{thin}")
    return "\n".join(lines) + "\n"


def cli_report(args: Any, out: Optional[TextIO] = None) -> int:
    out = out or sys.stdout
    records = list(latest_results(read_results(Path(args.run))).values())
    if not records:
        print(f"error: no results in {args.run}", file=sys.stderr)
        return 1
    cells = compute_cells(records, load_prices(getattr(args, "prices", None)))
    out.write(render_report(cells, bar=args.bar, top=args.top))
    return 0
