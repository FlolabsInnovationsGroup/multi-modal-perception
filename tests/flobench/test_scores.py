"""Wilson intervals, cells.json, score_table.json in ScoreRow format, the thin-cell refusal."""
from __future__ import annotations

import io
import json

import pytest

from florouter.score_table import ScoreRow, parse_rows

from flobench.report import render_report
from flobench.scores import SCORE_FIELDS, compute_cells, percentile, score_rows, wilson, write_scores


# Hand-computed with z = 1.959964: centre = (p + z^2/2n) / (1 + z^2/n),
# half = z * sqrt(p(1-p)/n + z^2/4n^2) / (1 + z^2/n).
@pytest.mark.parametrize("k,n,lo,hi", [
    (8, 10, 0.4902, 0.9433),
    (0, 10, 0.0, 0.2775),
    (10, 10, 0.7225, 1.0),
    (5, 10, 0.2366, 0.7634),
    (1, 1, 0.2065, 1.0),
    (85, 100, 0.7672, 0.9069),
    (51, 60, 0.7389, 0.9190),
])
def test_wilson_matches_hand_computed(k, n, lo, hi):
    a, b = wilson(k, n)
    assert a == pytest.approx(lo, abs=1e-4) and b == pytest.approx(hi, abs=1e-4)


def test_wilson_empty_and_fractional():
    assert wilson(0, 0) is None
    a, b = wilson(7.5, 10)  # mean over repeats
    assert 0.4 < a < 0.75 < b < 0.95


def test_sizing_guidance_in_spec_holds():
    # SPEC: near 0.85 the interval is about plus or minus 2*sqrt(.85*.15/n): 16 -> ~18 pts, 60 -> ~9, 300 -> ~4.
    for n, pts in ((16, 18), (60, 9), (300, 4)):
        lo, hi = wilson(0.85 * n, n)
        assert abs((hi - lo) / 2 * 100 - pts) < 2  # half-width in points


def test_percentile():
    assert percentile([], 50) is None
    assert percentile([5], 95) == 5
    assert percentile([1, 2, 3, 4], 50) == 2.5
    assert percentile(list(range(1, 101)), 95) == pytest.approx(95.05)


def rec(model, item, passed, *, task="qa", diff="easy", cls="typical", kind=None, cost=0.002, lat=100, rep=0,
        error=None, source="live", tok_in=100, tok_out=50, ts="2026-11-20T00:00:00+00:00"):
    return {"model": model, "model_version": model + "-v1", "item_id": item, "task_type": task, "difficulty": diff,
            "case_class": cls, "edge_kind": kind, "repeat": rep, "passed": passed, "error": error,
            "grader_error": False, "cost_usd": cost, "judge_cost_usd": 0.0, "latency_ms": lat, "grader": "exact",
            "source": source, "tokens_in": tok_in, "tokens_out": tok_out, "ts": ts}


def bank(model, n, passes, **kw):
    return [rec(model, f"qa-e-t-{i:03d}", i < passes, **kw) for i in range(n)]


def test_cells_split_typical_edge_and_kinds():
    records = bank("m", 6, 6) + [
        rec("m", "qa-e-e-100", False, cls="edge", kind="boundary"),
        rec("m", "qa-e-e-101", True, cls="edge", kind="boundary"),
        rec("m", "qa-e-e-102", False, cls="edge", kind="unit_trap", error="HTTP 500", cost=None, lat=None),
    ]
    (c,) = compute_cells(records)
    # The errored edge item is left out of n and the pass rate.
    assert c["n_items"] == 8 and c["n_items_attempted"] == 9
    assert c["pooled"]["pass_rate"] == pytest.approx(7 / 8, abs=1e-4)
    assert c["typical"]["n"] == 6 and c["typical"]["pass_rate"] == 1.0
    assert c["edge"]["n"] == 2 and c["edge"]["pass_rate"] == 0.5
    assert c["edge_kinds"]["boundary"]["pass_rate"] == 0.5 and "unit_trap" not in c["edge_kinds"]
    assert c["errors"] == {"request": 1, "grader": 0, "total": 1, "attempts": 9, "share": round(1 / 9, 4)}
    assert c["cost_per_request_usd"] == pytest.approx(0.002)
    lo, hi = wilson(7, 8)
    assert c["pooled"]["ci95"] == [round(lo, 4), round(hi, 4)]


def test_repeats_do_not_inflate_n():
    records = [rec("m", "qa-e-t-001", True, rep=0), rec("m", "qa-e-t-001", False, rep=1),
               rec("m", "qa-e-t-002", True, rep=0), rec("m", "qa-e-t-002", True, rep=1)]
    (c,) = compute_cells(records)
    assert c["n_items"] == 2 and c["n_results"] == 4 and c["pooled"]["pass_rate"] == 0.75


def test_errors_are_never_passes_and_never_counted():
    (c,) = compute_cells([rec("m", "qa-e-t-001", True, error="boom")])
    assert c["n_items"] == 0 and c["pooled"]["pass_rate"] is None
    rows, thin, _ = score_rows([c], 0)
    assert rows == [] and thin == [c]  # n = 0 never becomes a row, whatever --min-items says


def test_grader_errors_left_out_like_request_errors():
    r = rec("m", "qa-e-t-001", False)
    r["grader_error"] = True
    (c,) = compute_cells([r, rec("m", "qa-e-t-002", True)])
    assert c["n_items"] == 1 and c["pooled"]["pass_rate"] == 1.0
    assert c["errors"]["grader"] == 1 and c["errors"]["request"] == 0 and c["errors"]["share"] == 0.5


def test_two_errors_in_ten_pass_rate_over_eight(tmp_path):
    records = bank("m", 10, 6)  # items 0-5 pass, 6-9 fail
    records[0].update(error="HTTP 429: quota", passed=False, cost_usd=None, latency_ms=None)
    records[9]["grader_error"] = True
    (c,) = compute_cells(records)
    assert c["n_items"] == 8 and c["pooled"]["pass_rate"] == pytest.approx(5 / 8, abs=1e-4)
    assert c["errors"]["total"] == 2 and c["errors"]["attempts"] == 10 and c["errors"]["share"] == 0.2
    _, _, warnings = score_rows([c], 1)
    assert not any("ERRORS EXCEED" in w for w in warnings)  # exactly 20% is not "more than 20%"


def test_all_429_cell_gets_no_row_and_a_warning(tmp_path):
    quota = [rec("q", f"qa-e-t-{i:03d}", False, error="HTTP 429: quota exceeded", cost=None, lat=None)
             for i in range(8)]
    records = quota + bank("ok", 8, 6) + bank("flaky", 10, 10)
    for r in records[-3:]:
        r.update(error="HTTP 503", passed=False)  # 3/10 = 30% errors
    run = tmp_path / "run"
    run.mkdir()
    (run / "results.jsonl").write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")
    out = io.StringIO()
    res = write_scores(run, min_items=5, out=out)
    text = out.getvalue()
    assert sorted(r["model"] for r in res["rows"]) == ["flaky", "ok"]
    assert next(r for r in res["rows"] if r["model"] == "flaky")["pass_rate"] == 1.0  # 7 of 7 answered
    assert "q qa/easy: n=0 after leaving out errors (8/8 attempts errored = 100%: 8 request, 0 grader)" in text
    assert "the cell was mostly errors" in text
    warning = next(w for w in res["warnings"] if "ERRORS EXCEED 20%" in w)
    assert "q qa/easy" in warning and "flaky qa/easy" in warning and "ok qa/easy" not in warning
    assert "WARNING: ERRORS EXCEED 20%" in text
    table = json.loads((run / "score_table.json").read_text(encoding="utf-8"))
    assert {r["model"] for r in table["rows"]} == {"flaky", "ok"} and table["warnings"]
    (q,) = [c for c in json.loads((run / "cells.json").read_text(encoding="utf-8"))["cells"] if c["model"] == "q"]
    assert q["errors"]["share"] == 1.0 and q["n_items"] == 0


def test_tested_at_is_the_oldest_result():
    records = [rec("m", "qa-e-t-001", True, ts="2026-11-21T09:00:00+00:00"),
               rec("m", "qa-e-t-002", True, ts="2026-11-19T23:30:00+00:00"),
               rec("m", "qa-e-t-003", True, ts="2026-11-20T01:00:00+02:00")]  # = 2026-11-19T23:00Z, oldest
    (c,) = compute_cells(records)
    assert c["tested_at"] == "2026-11-20T01:00:00+02:00"
    rows, _, _ = score_rows([c], 1)
    assert rows[0]["tested_at"] == c["tested_at"]


def test_mixed_model_versions_warn(tmp_path):
    records = bank("m", 3, 3)
    records[0]["model_version"] = "m-v2"
    (c,) = compute_cells(records)
    assert c["model_version"] == "m-v1" and c["model_versions"] == ["m-v1", "m-v2"]
    run = tmp_path / "run"
    run.mkdir()
    (run / "results.jsonl").write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")
    out = io.StringIO()
    write_scores(run, min_items=1, out=out)
    assert "warning: m qa/easy mixes model versions m-v1, m-v2" in out.getvalue()
    out = io.StringIO()
    single = bank("n", 2, 2)
    (run / "results.jsonl").write_text("".join(json.dumps(r) + "\n" for r in single), encoding="utf-8")
    write_scores(run, min_items=1, out=out)
    assert "mixes model versions" not in out.getvalue()


def test_thin_cell_refusal_and_row_format(tmp_path):
    records = bank("big", 40, 34, lat=200) + bank("small", 10, 10)
    run = tmp_path / "run"
    run.mkdir()
    (run / "results.jsonl").write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")
    out = io.StringIO()
    res = write_scores(run, min_items=30, out=out)
    assert [r["model"] for r in res["rows"]] == ["big"]
    assert "small qa/easy: n=10" in out.getvalue() and "refused 1 thin cell" in out.getvalue()
    table = json.loads((run / "score_table.json").read_text(encoding="utf-8"))
    for row in table["rows"]:
        assert tuple(row) == SCORE_FIELDS
        assert set(row) == set(ScoreRow.model_fields)
    rows = parse_rows((run / "score_table.json").read_text(encoding="utf-8"), is_csv=False)
    (row,) = rows
    assert row.pass_rate == pytest.approx(0.85) and row.n_items == 40 and row.model_version == "big-v1"
    assert row.latency_p50_ms == 200 and row.cost_per_request_usd == pytest.approx(0.002)
    cells = json.loads((run / "cells.json").read_text(encoding="utf-8"))["cells"]
    assert {c["model"] for c in cells} == {"big", "small"}


def test_last_result_line_wins(tmp_path):
    run = tmp_path / "run"
    run.mkdir()
    lines = [rec("m", "qa-e-t-001", False, error="HTTP 503"), rec("m", "qa-e-t-001", True)]
    (run / "results.jsonl").write_text("".join(json.dumps(r) + "\n" for r in lines), encoding="utf-8")
    res = write_scores(run, min_items=1, out=io.StringIO())
    assert res["rows"][0]["pass_rate"] == 1.0


def test_offline_cells_have_null_cost_and_latency_and_warn():
    records = bank("claude-haiku", 30, 27, cost=None, lat=None, source="offline", tok_in=400, tok_out=200)
    cells = compute_cells(records)
    assert cells[0]["cost_per_request_usd"] is None and cells[0]["latency_p50_ms"] is None
    rows, thin, warnings = score_rows(cells, 30)
    assert rows[0]["cost_per_request_usd"] == 0.0 and rows[0]["latency_p50_ms"] == 0
    assert any("COSTS ARE MISSING" in w for w in warnings) and any("LATENCY IS MISSING" in w for w in warnings)
    priced = compute_cells(records, {"claude-haiku": {"input_per_mtok": 1.0, "output_per_mtok": 5.0}})
    rows, _, warnings = score_rows(priced, 30)
    assert rows[0]["cost_per_request_usd"] == pytest.approx((400 * 1 + 200 * 5) / 1e6)
    assert not any("COSTS" in w for w in warnings)


def test_report_renders_sections():
    records = bank("cheap", 30, 27, cost=0.001) + bank("dear", 30, 30, cost=0.01) + bank("bad", 30, 3, cost=0.0001)
    text = render_report(compute_cells(records), bar=0.85)
    assert "FEWEST ITEMS" in text and "WIDEST INTERVALS" in text
    assert "dear" in text.split("CLEAR DIFFERENCES")[1]
    cheapest = text.split("CHEAPEST MODEL")[1]
    assert "cheap" in cheapest and "$0.001000/req" in cheapest
