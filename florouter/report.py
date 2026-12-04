"""Summarise the decision log.

    python -m florouter.report florouter_data/decision_log.jsonl [--days 7]

Reports what the log alone can show: causes, fallback rate, spend by app and
model, and routing overhead against NFR-1 and NFR-2. The rest of FR-28 (spend
against the one-model baseline, misroute rate, classifier accuracy) needs
FloBrain's shadow-eval grades and is not computed here.
"""
from __future__ import annotations

import argparse
import math
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

from .decision_log import read_records


def percentile(values: list[float], pct: float) -> Optional[float]:
    if not values:
        return None
    ordered = sorted(values)
    return ordered[max(0, math.ceil(pct / 100 * len(ordered)) - 1)]


def summarise(records: list[dict[str, Any]]) -> dict[str, Any]:
    causes = Counter(r.get("cause") or "MISSING" for r in records)
    routed = [r for r in records if r.get("cause") in {"routed", "pinned"}]
    fallbacks = sum(1 for r in routed if r.get("fallback_used"))
    spend_app: dict[str, float] = defaultdict(float)
    spend_model: dict[str, float] = defaultdict(float)
    for r in records:
        cost = r.get("cost_usd")
        if isinstance(cost, (int, float)):
            spend_app[r.get("app") or "unknown"] += cost
            spend_model[r.get("served_model") or r.get("chosen_model") or "unknown"] += cost
    by_source = {
        source: [r["routing_ms"] for r in records
                 if r.get("label_source") == source and isinstance(r.get("routing_ms"), (int, float))]
        for source in ("classifier", "app")
    }
    return {
        "requests": len(records),
        "causes": dict(causes.most_common()),
        "records_without_cause": causes.get("MISSING", 0),
        "fallback_rate": round(fallbacks / len(routed), 4) if routed else None,
        "spend_usd": round(sum(spend_app.values()), 6),
        "spend_by_app": {k: round(v, 6) for k, v in sorted(spend_app.items())},
        "spend_by_model": {k: round(v, 6) for k, v in sorted(spend_model.items())},
        "routing_ms": {
            source: {"n": len(values), "p50": percentile(values, 50), "p95": percentile(values, 95)}
            for source, values in by_source.items()
        },
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Summarise the FloRouter decision log.")
    parser.add_argument("log", type=Path)
    parser.add_argument("--days", type=float, default=None, help="only records from the last N days")
    args = parser.parse_args()
    since = datetime.now(timezone.utc) - timedelta(days=args.days) if args.days else None
    summary = summarise(read_records(args.log, since))

    print(f"requests: {summary['requests']}")
    print("causes:")
    for cause, count in summary["causes"].items():
        print(f"  {cause:<20} {count}")
    print(f"records without a cause: {summary['records_without_cause']}  (NFR-12 target: 0)")
    rate = summary["fallback_rate"]
    print(f"fallback rate (routed and pinned): {'n/a' if rate is None else f'{rate:.1%}'}")
    print(f"spend: ${summary['spend_usd']:.6f}")
    for label, table in (("by app", summary["spend_by_app"]), ("by model", summary["spend_by_model"])):
        for name, value in table.items():
            print(f"  {label:<9} {name:<32} ${value:.6f}")
    targets = {"classifier": "NFR-1 target: p50 <= 200, p95 <= 500", "app": "NFR-2 target: p95 <= 20"}
    for source, stats in summary["routing_ms"].items():
        print(f"routing ms, label from {source}: n={stats['n']} p50={stats['p50']} p95={stats['p95']}  ({targets[source]})")


if __name__ == "__main__":
    main()
