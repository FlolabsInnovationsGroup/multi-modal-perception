"""Write a PLACEHOLDER score table so FloRouter can be run before FloBrain has one.

    python -m florouter.tools.sample_scores

The numbers are invented to exercise routing. They are not measurements of any
model. The real table comes from FloBrain test runs on real FloLabs prompts
(FR-22, FR-23). Rows are stamped with the current time, because FloRouter stops
routing to a model once its scores pass the staleness limit (FR-5); re-run this
when the sample has gone stale.
"""
from __future__ import annotations

import argparse
import json
from datetime import datetime, timezone
from pathlib import Path

DEFAULT_OUT = Path(__file__).resolve().parent.parent / "data" / "score_table.sample.json"

# model -> (easy pass rate, hard pass rate, easy cost USD, p50 latency ms)
MODELS = {
    "groq/openai/gpt-oss-20b": (0.90, 0.62, 0.00004, 450),
    "cohere_chat/command-r7b-12-2024": (0.93, 0.78, 0.00008, 600),
    "gemini/gemini-3.5-flash-lite": (0.95, 0.88, 0.00020, 800),
    "groq/openai/gpt-oss-120b": (0.98, 0.95, 0.00100, 1100),
}

# task type -> (shift applied to easy pass rates, shift applied to hard pass rates)
TASKS = {
    "summarise": (0.00, 0.00),
    "extraction": (0.02, 0.03),
    "code_review": (-0.08, -0.06),
    "code_generation": (-0.04, -0.05),
    "qa": (0.00, -0.02),
    "reasoning": (-0.03, -0.10),
    "writing": (0.02, 0.04),
    "translation": (0.01, 0.00),
}


def build_rows(now: datetime) -> list[dict]:
    rows = []
    for task, (easy_shift, hard_shift) in TASKS.items():
        for model, (easy, hard, cost, p50) in MODELS.items():
            for difficulty, rate, shift, cost_factor in (
                ("easy", easy, easy_shift, 1),
                ("hard", hard, hard_shift, 3),
            ):
                rows.append({
                    "task_type": task,
                    "difficulty": difficulty,
                    "model": model,
                    "model_version": "placeholder",
                    "pass_rate": round(min(0.99, max(0.0, rate + shift)), 2),
                    "n_items": 0,
                    "cost_per_request_usd": round(cost * cost_factor, 6),
                    "latency_p50_ms": p50 * cost_factor,
                    "latency_p95_ms": p50 * cost_factor * 2,
                    "grader": "placeholder",
                    "tested_at": now.isoformat(),
                })
    return rows


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    args = parser.parse_args()
    now = datetime.now(timezone.utc).replace(microsecond=0)
    payload = {
        "note": "PLACEHOLDER scores for exercising FloRouter. Not measurements. Replace with FloBrain's table.",
        "generated_at": now.isoformat(),
        "rows": build_rows(now),
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    print(f"wrote {len(payload['rows'])} placeholder rows to {args.out}")


if __name__ == "__main__":
    main()
