"""Turn a run's results.jsonl into cells.json and FloRouter's score_table.json.

Pass rates are per item (the mean over repeats), so n is the number of distinct
items, never inflated by repeats. Intervals are 95% Wilson score intervals.
Results that ended in a request error or a grader error say nothing about the
model's ability (a 429 quota error is not a wrong answer), so they are left out of
n and of the pass rate and reported separately (count and share of attempts).
Cells with fewer than --min-items items get no score-table row (they are listed
as thin), because a routing decision should not rest on a handful of items.
"""
from __future__ import annotations

import json
import math
import sys
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Optional

import yaml

from flobench.runner import latest_results, read_results

Z95 = 1.959963984540054
SCORE_FIELDS = (
    "task_type", "difficulty", "model", "model_version", "pass_rate", "n_items",
    "cost_per_request_usd", "latency_p50_ms", "latency_p95_ms", "grader", "tested_at",
)
ERROR_SHARE_WARN = 0.20  # warn about every cell where errors exceed this share of attempts


def is_error(rec: dict) -> bool:
    """A result that ended in a request error or a grader error (not a verdict on the answer)."""
    return bool(rec.get("error") or rec.get("grader_error"))


def wilson(successes: float, n: int, z: float = Z95) -> Optional[tuple[float, float]]:
    """95% Wilson score interval; `successes` may be fractional (mean over repeats)."""
    if n <= 0:
        return None
    p = successes / n
    z2 = z * z
    denom = 1 + z2 / n
    centre = (p + z2 / (2 * n)) / denom
    half = z * math.sqrt(max(0.0, p * (1 - p) / n + z2 / (4 * n * n))) / denom
    return (max(0.0, centre - half), min(1.0, centre + half))


def percentile(values: list[float], q: float) -> Optional[float]:
    """Linear-interpolated percentile, q in [0, 100]."""
    if not values:
        return None
    vals = sorted(values)
    if len(vals) == 1:
        return float(vals[0])
    pos = (len(vals) - 1) * q / 100.0
    lo = math.floor(pos)
    hi = math.ceil(pos)
    return vals[lo] + (vals[hi] - vals[lo]) * (pos - lo)


def rate_block(item_scores: dict[str, float]) -> dict[str, Any]:
    n = len(item_scores)
    s = sum(item_scores.values())
    ci = wilson(s, n)
    return {
        "n": n,
        "pass_rate": round(s / n, 4) if n else None,
        "ci95": [round(ci[0], 4), round(ci[1], 4)] if ci else None,
    }


def load_prices(path: Optional[Path]) -> dict[str, dict[str, float]]:
    """prices.yaml: {models: {name: {input_per_mtok: x, output_per_mtok: y}}} (or the inner mapping)."""
    if not path:
        return {}
    data = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    if isinstance(data, dict) and isinstance(data.get("models"), dict):
        data = data["models"]
    elif isinstance(data, dict) and "models" in data and data["models"] is None:
        data = {}
    if not isinstance(data, dict):
        raise ValueError(f"{path}: expected a mapping of model -> prices")
    prices: dict[str, dict[str, float]] = {}
    for model, p in data.items():
        if not isinstance(p, dict) or not {"input_per_mtok", "output_per_mtok"} <= set(p):
            raise ValueError(f"{path}: {model}: needs input_per_mtok and output_per_mtok")
        prices[str(model)] = {"input_per_mtok": float(p["input_per_mtok"]), "output_per_mtok": float(p["output_per_mtok"])}
    return prices


def _item_hashes() -> dict[str, str]:
    try:
        from flobench.items import load_items

        return {li.item.id: li.item.content_hash() for li in load_items(check_graders=False).items}
    except Exception:  # noqa: BLE001 - stale detection is best-effort
        return {}


def _oldest_ts(stamps: list[str]) -> str:
    """The earliest ISO timestamp (compared as datetimes when they parse, else as strings)."""
    def key(s: str) -> tuple[int, Any]:
        try:
            dt = datetime.fromisoformat(s)
        except (TypeError, ValueError):
            return (1, s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return (0, dt)

    parsed = [s for s in stamps if key(s)[0] == 0]
    return min(parsed, key=key) if parsed else min(stamps)


def compute_cells(records: Iterable[dict], prices: Optional[dict[str, dict[str, float]]] = None,
                  item_hashes: Optional[dict[str, str]] = None) -> list[dict[str, Any]]:
    prices = prices or {}
    groups: dict[tuple[str, str, str], list[dict]] = defaultdict(list)
    for rec in records:
        groups[(rec["model"], rec["task_type"], rec["difficulty"])].append(rec)
    cells = []
    for (model, task, diff), recs in sorted(groups.items()):
        per_item: dict[str, list[bool]] = defaultdict(list)
        item_info: dict[str, dict] = {}
        for r in recs:
            item_info[r["item_id"]] = r
            if not is_error(r):  # errors are not answers: out of n and the pass rate
                per_item[r["item_id"]].append(bool(r.get("passed")))
        score = {i: sum(v) / len(v) for i, v in per_item.items()}
        typical = {i: s for i, s in score.items() if item_info[i].get("case_class") == "typical"}
        edge = {i: s for i, s in score.items() if item_info[i].get("case_class") == "edge"}
        kinds: dict[str, dict[str, float]] = defaultdict(dict)
        for i, s in edge.items():
            kinds[str(item_info[i].get("edge_kind"))][i] = s
        sources = {r.get("source", "live") for r in recs}
        offline = sources == {"offline"}
        ok = [r for r in recs if not r.get("error")]
        lat = [float(r["latency_ms"]) for r in ok if r.get("latency_ms") is not None]
        costs = [float(r["cost_usd"]) for r in recs if r.get("cost_usd") is not None]
        versions = Counter(r.get("model_version") for r in recs if r.get("model_version"))
        stamps = [r.get("ts") for r in recs if r.get("ts")]
        n_req_err = sum(1 for r in recs if r.get("error"))
        n_grader_err = sum(1 for r in recs if r.get("grader_error") and not r.get("error"))
        n_err = sum(1 for r in recs if is_error(r))
        est_cost = None
        if model in prices:
            p = prices[model]
            per = [((r.get("tokens_in") or 0) * p["input_per_mtok"] + (r.get("tokens_out") or 0) * p["output_per_mtok"]) / 1e6
                   for r in recs if not r.get("error")]
            est_cost = sum(per) / len(per) if per else None
        stale = 0
        if item_hashes:
            stale = sum(1 for i, r in item_info.items() if r.get("item_hash") and item_hashes.get(i) not in (None, r.get("item_hash")))
        cells.append(
            {
                "model": model,
                "task_type": task,
                "difficulty": diff,
                "model_version": versions.most_common(1)[0][0] if versions else "",
                "model_versions": sorted(versions),
                "source": "offline" if offline else ("live" if sources == {"live"} else "mixed"),
                "n_items": len(score),
                "n_results": len(recs),
                "pooled": rate_block(score),
                "typical": rate_block(typical),
                "edge": rate_block(edge),
                "edge_kinds": {k: rate_block(v) for k, v in sorted(kinds.items())},
                "n_items_attempted": len(item_info),
                "errors": {
                    "request": n_req_err,
                    "grader": n_grader_err,
                    "total": n_err,
                    "attempts": len(recs),
                    "share": round(n_err / len(recs), 4) if recs else 0.0,
                },
                "cost_per_request_usd": None if offline or not costs else round(sum(costs) / len(costs), 8),
                "cost_known_n": 0 if offline else len(costs),
                "estimated_cost_per_request_usd": None if est_cost is None else round(est_cost, 8),
                "latency_p50_ms": None if offline or not lat else int(round(percentile(lat, 50))),
                "latency_p95_ms": None if offline or not lat else int(round(percentile(lat, 95))),
                "tokens_estimated": any(r.get("tokens_estimated") for r in recs),
                "graders": sorted({str(r.get("grader")) for r in recs}),
                "stale_items": stale,
                # The oldest result: the cell is only as fresh as its stalest measurement.
                "tested_at": _oldest_ts(stamps) if stamps else datetime.now(timezone.utc).isoformat(timespec="seconds"),
            }
        )
    return cells


def score_rows(cells: list[dict], min_items: int) -> tuple[list[dict], list[dict], list[str]]:
    """Rows for cells with n >= min_items (n counts error-free items only); the thin cells;
    warnings about missing cost/latency and about cells with many errors."""
    rows, thin, warnings = [], [], []
    no_cost, no_lat = set(), set()
    for c in cells:
        if c["n_items"] < min_items or not c["n_items"]:
            thin.append(c)
            continue
        cost = c["cost_per_request_usd"]
        if cost is None:
            cost = c["estimated_cost_per_request_usd"]
        if cost is None:
            cost = 0.0
            no_cost.add(c["model"])
        if c["latency_p50_ms"] is None:
            no_lat.add(c["model"])
        rows.append(
            {
                "task_type": c["task_type"],
                "difficulty": c["difficulty"],
                "model": c["model"],
                "model_version": c["model_version"],
                "pass_rate": c["pooled"]["pass_rate"],
                "n_items": c["n_items"],
                "cost_per_request_usd": cost,
                "latency_p50_ms": c["latency_p50_ms"] or 0,
                "latency_p95_ms": c["latency_p95_ms"] or 0,
                "grader": "flobench:" + "|".join(c["graders"]),
                "tested_at": c["tested_at"],
            }
        )
    if no_cost:
        warnings.append(
            "COSTS ARE MISSING for " + ", ".join(sorted(no_cost))
            + ": cost_per_request_usd is 0 in those rows, so the router will think they are free. "
            "Pass --prices with real per-token prices (offline runs) or run through LiteLLM (live)."
        )
    if no_lat:
        warnings.append(
            "LATENCY IS MISSING for " + ", ".join(sorted(no_lat))
            + ": latency_p50_ms/latency_p95_ms are 0 in those rows (offline answers have no latency)."
        )
    erroring = [c for c in cells if error_share(c) > ERROR_SHARE_WARN]
    if erroring:
        warnings.append(
            f"ERRORS EXCEED {ERROR_SHARE_WARN:.0%} OF ATTEMPTS in " + "; ".join(
                f"{c['model']} {c['task_type']}/{c['difficulty']} ({error_counts(c)})" for c in erroring)
            + ". Error results are left out of n and the pass rate; fix the cause (quota, keys, judge) and "
            "re-run with --retry-errors."
        )
    return rows, thin, warnings


def error_share(cell: dict) -> float:
    return float(cell.get("errors", {}).get("share") or 0.0)


def error_counts(cell: dict) -> str:
    e = cell["errors"]
    return (f"{e['total']}/{e['attempts']} attempts errored = {e['share']:.0%}: "
            f"{e['request']} request, {e['grader']} grader")


def write_scores(run_dir: Path, *, min_items: int = 30, prices_path: Optional[Path] = None,
                 out=None) -> dict[str, Any]:
    out = out or sys.stdout
    run_dir = Path(run_dir)
    records = list(latest_results(read_results(run_dir)).values())
    if not records:
        raise ValueError(f"no results in {run_dir}")
    prices = load_prices(prices_path)
    cells = compute_cells(records, prices, _item_hashes())
    rows, thin, warnings = score_rows(cells, min_items)
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    (run_dir / "cells.json").write_text(
        json.dumps({"generated_at": now, "min_items": min_items, "cells": cells}, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
    table = {"generated_at": now, "generated_by": "flobench", "min_items": min_items, "warnings": warnings, "rows": rows}
    (run_dir / "score_table.json").write_text(json.dumps(table, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"cells.json: {len(cells)} cell(s); score_table.json: {len(rows)} row(s) -> {run_dir}", file=out)
    if thin:
        print(f"refused {len(thin)} thin cell(s) with fewer than {min_items} items (no row written):", file=out)
        for c in thin:
            line = f"  {c['model']} {c['task_type']}/{c['difficulty']}: n={c['n_items']}"
            if c["errors"]["total"]:
                line += f" after leaving out errors ({error_counts(c)})"
                if c["n_items_attempted"] >= min_items or error_share(c) > 0.5:
                    line += ": the cell was mostly errors"
            print(line, file=out)
    errored = [c for c in cells if c["errors"]["total"]]
    if errored:
        print("errors (left out of n and the pass rate):", file=out)
        for c in errored:
            print(f"  {c['model']} {c['task_type']}/{c['difficulty']}: {error_counts(c)}", file=out)
    stale = sum(c["stale_items"] for c in cells)
    if stale:
        print(f"warning: {stale} result(s) were graded against an older version of their item", file=out)
    for c in cells:
        if len(c["model_versions"]) > 1:
            print(f"warning: {c['model']} {c['task_type']}/{c['difficulty']} mixes model versions "
                  f"{', '.join(c['model_versions'])} (model_version reports the most common, "
                  f"{c['model_version']})", file=out)
    for w in warnings:
        bar = "!" * 78
        print(f"{bar}\nWARNING: {w}\n{bar}", file=out)
    return {"cells": cells, "rows": rows, "thin": thin, "warnings": warnings}


def cli_scores(args: Any) -> int:
    try:
        res = write_scores(args.run, min_items=args.min_items, prices_path=args.prices)
    except (ValueError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    if not res["rows"]:
        print("no cell has enough items for a score-table row; score_table.json has no rows "
              "(FloRouter will reject it). Lower --min-items only for pipeline checks.", file=sys.stderr)
        return 1
    return 0
