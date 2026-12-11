"""Offline path: export answer sheets, import answers, score an offline run."""
from __future__ import annotations

import io
import json
import subprocess
import sys

import pytest

from flobench.config import Settings
from flobench.offline import LeakError, export_sheets, import_answers, sheet_id
from flobench.runner import read_results
from flobench.scores import write_scores

from .conftest import FIXTURE_ITEMS, ROOT


def sheets(dir_):
    out = {}
    for f in sorted(dir_.glob("*.jsonl")):
        out[f.name] = [json.loads(line) for line in f.read_text(encoding="utf-8").splitlines()]
    return out


def test_export_has_no_grading_information(tmp_path, fixture_items):
    manifest = export_sheets(fixture_items, tmp_path, batch_size=3)
    files = sheets(tmp_path)
    assert files and set(manifest["batches"]) == set(files)
    raw = "".join(f.read_text(encoding="utf-8") for f in tmp_path.glob("*.jsonl"))
    for line_list in files.values():
        for line in line_list:
            assert list(line) == ["id", "system", "prompt", "max_tokens"]
            assert line["id"].startswith("q") and len(line["id"]) == 11
    by_id = {i.id: i for i in fixture_items}
    for item in fixture_items:
        assert item.id not in raw  # ids encode difficulty and case class
        if item.reference and len(item.reference) > 12 and item.reference not in item.prompt:
            assert item.reference not in raw
        assert json.dumps(item.grader, ensure_ascii=False) not in raw
    for word in ('"grader"', '"reference"', '"wrong"', '"edge_kind"', '"case_class"', '"tags"', '"notes"',
                 "typical", "boundary", "multilingual"):
        assert word not in raw, word
    # Manifest: every exported item exactly once, batches no larger than batch_size, ids consistent
    listed = [e for batch in manifest["batches"].values() for e in batch]
    assert sorted(e["item_id"] for e in listed) == sorted(by_id)
    assert all(e["sheet_id"] == sheet_id(e["item_id"]) for e in listed)
    for name, batch in manifest["batches"].items():
        assert len(batch) <= 3
        task = name.rsplit("_", 1)[0]
        assert all(by_id[e["item_id"]].task_type == task for e in batch)
        assert [e["sheet_id"] for e in batch] == [line["id"] for line in files[name]]
    on_disk = json.loads((tmp_path / "MANIFEST.json").read_text(encoding="utf-8"))
    assert on_disk["batches"] == manifest["batches"]


def test_export_cli(tmp_path):
    res = subprocess.run([sys.executable, "-m", "flobench", "export", "--items", str(FIXTURE_ITEMS), "--tasks",
                          "qa,code_generation", "--batch-size", "4", "--out", str(tmp_path / "sheets")],
                         cwd=ROOT, capture_output=True, text=True, encoding="utf-8")
    assert res.returncode == 0, res.stderr
    names = sorted(p.name for p in (tmp_path / "sheets").glob("*.jsonl"))
    assert names == ["code_generation_1.jsonl", "code_generation_2.jsonl", "qa_1.jsonl", "qa_2.jsonl"]


def answer_key(fixture_items, which="reference"):
    return {i.id: getattr(i, which) for i in fixture_items if getattr(i, which) is not None}


def write_answers(path, rows):
    path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")
    return path


def test_import_grades_answers_missing_and_duplicates(tmp_path, fixture_items):
    export_sheets(fixture_items, tmp_path / "sheets", batch_size=64)
    objective = [i for i in fixture_items if i.selftest]
    refs = answer_key(objective)
    rows = [{"id": sheet_id(iid), "answer": ans} for iid, ans in refs.items()]
    dropped = rows.pop(0)  # one missing answer
    rows.append({"id": rows[0]["id"], "answer": "a second, different answer"})  # duplicate
    rows.append({"id": "q0000000000", "answer": "who am I"})  # unknown
    rows.append({"id": objective[-1].id, "answer": refs[objective[-1].id]})  # plain item ids work too (dup)
    ans_dir = tmp_path / "answers"
    ans_dir.mkdir()
    write_answers(ans_dir / "all.jsonl", rows)
    summary = import_answers(model="claude-haiku", answer_paths=[ans_dir], run_dir=tmp_path / "run",
                             items=fixture_items, settings=Settings(), version="haiku-test",
                             manifest=tmp_path / "sheets" / "MANIFEST.json")
    assert summary["graded"] == len(refs) - 1
    assert summary["missing"] == len(fixture_items) - (len(refs) - 1)
    assert len(summary["duplicates"]) == 2 and len(summary["unknown"]) == 1
    recs = read_results(tmp_path / "run")
    assert len(recs) == len(fixture_items)
    by_item = {r["item_id"]: r for r in recs}
    missing_id = next(i for i in refs if sheet_id(i) == dropped["id"])
    assert not by_item[missing_id]["passed"] and by_item[missing_id]["reason"] == "no answer"
    for iid in refs:
        if iid != missing_id:
            assert by_item[iid]["passed"], (iid, by_item[iid]["reason"])
    for r in recs:
        assert r["source"] == "offline" and r["model"] == "claude-haiku" and r["model_version"] == "haiku-test"
        assert r["tokens_estimated"] is True and r["cost_usd"] is None and r["latency_ms"] is None
    judge_rec = by_item["writing-e-t-005"]  # judge items: no judge client offline -> grader error
    assert not judge_rec["passed"]


def test_import_wrong_answers_fail(tmp_path, fixture_items):
    objective = [i for i in fixture_items if i.selftest]
    rows = [{"id": iid, "answer": ans} for iid, ans in answer_key(objective, "wrong").items()]
    write_answers(tmp_path / "a.jsonl", rows)
    s = import_answers(model="m", answer_paths=[tmp_path / "a.jsonl"], run_dir=tmp_path / "run",
                       items=objective, settings=Settings())
    assert s["passed"] == 0 and s["graded"] == len(objective)


@pytest.mark.parametrize("leak", ["grader", "reference", "wrong"])
def test_import_refuses_leaked_answer_key(tmp_path, fixture_items, leak):
    rows = [{"id": "qa-e-t-001", "answer": "Paris"}, {"id": "qa-e-t-002", "answer": "H2O", leak: "x"}]
    write_answers(tmp_path / "a.jsonl", rows)
    with pytest.raises(LeakError):
        import_answers(model="m", answer_paths=[tmp_path / "a.jsonl"], run_dir=tmp_path / "run",
                       items=fixture_items, settings=Settings())
    assert not (tmp_path / "run" / "results.jsonl").exists()


def test_import_cli_refuses_leak_with_nonzero_exit(tmp_path):
    write_answers(tmp_path / "a.jsonl", [{"id": "qa-e-t-001", "answer": "Paris", "reference": "Paris"}])
    res = subprocess.run([sys.executable, "-m", "flobench", "import", "--model", "m", "--answers",
                          str(tmp_path / "a.jsonl"), "--out", str(tmp_path / "run"), "--items", str(FIXTURE_ITEMS)],
                         cwd=ROOT, capture_output=True, text=True, encoding="utf-8")
    assert res.returncode == 3 and "REFUSED" in res.stderr


def test_import_non_text_answer_fails(tmp_path, fixture_items):
    write_answers(tmp_path / "a.jsonl", [{"id": "qa-e-t-001", "answer": None}, {"id": "qa-e-t-002", "answer": 42}])
    import_answers(model="m", answer_paths=[tmp_path / "a.jsonl"], run_dir=tmp_path / "run",
                   items=[i for i in fixture_items if i.task_type == "qa"], settings=Settings())
    recs = {r["item_id"]: r for r in read_results(tmp_path / "run")}
    assert not recs["qa-e-t-001"]["passed"] and not recs["qa-e-t-002"]["passed"]


def test_scores_and_report_on_offline_run(tmp_path, fixture_items):
    objective = [i for i in fixture_items if i.selftest]
    rows = [{"id": sheet_id(iid), "answer": ans} for iid, ans in answer_key(objective).items()]
    write_answers(tmp_path / "a.jsonl", rows)
    import_answers(model="claude-sonnet", answer_paths=[tmp_path / "a.jsonl"], run_dir=tmp_path / "run",
                   items=objective, settings=Settings(), version="v-test")
    out = io.StringIO()
    res = write_scores(tmp_path / "run", min_items=1, out=out)
    assert "COSTS ARE MISSING" in out.getvalue() and "LATENCY IS MISSING" in out.getvalue()
    cells = json.loads((tmp_path / "run" / "cells.json").read_text(encoding="utf-8"))["cells"]
    assert all(c["cost_per_request_usd"] is None and c["latency_p50_ms"] is None and c["latency_p95_ms"] is None
               for c in cells)
    assert all(r["cost_per_request_usd"] == 0 and r["latency_p50_ms"] == 0 for r in res["rows"])
    assert all(c["pooled"]["pass_rate"] == 1.0 for c in cells)

    from florouter.score_table import parse_rows

    parsed = parse_rows((tmp_path / "run" / "score_table.json").read_text(encoding="utf-8"), is_csv=False)
    assert {r.model for r in parsed} == {"claude-sonnet"} and parsed[0].model_version == "v-test"

    prices = tmp_path / "prices.yaml"
    prices.write_text("models:\n  claude-sonnet: {input_per_mtok: 3.0, output_per_mtok: 15.0}\n", encoding="utf-8")
    out = io.StringIO()
    res = write_scores(tmp_path / "run", min_items=1, prices_path=prices, out=out)
    assert "COSTS ARE MISSING" not in out.getvalue() and "LATENCY IS MISSING" in out.getvalue()
    assert all(r["cost_per_request_usd"] > 0 for r in res["rows"])

    rep = subprocess.run([sys.executable, "-m", "flobench", "report", "--run", str(tmp_path / "run"),
                          "--prices", str(prices)], cwd=ROOT, capture_output=True, text=True, encoding="utf-8")
    assert rep.returncode == 0 and "claude-sonnet" in rep.stdout and "/req" in rep.stdout


def test_shipped_prices_file_is_sourced_and_sane():
    from flobench.scores import load_prices

    path = ROOT / "flobench" / "prices.yaml"
    text = path.read_text(encoding="utf-8")
    assert "Claude API reference" in text and "2026-11-03" in text  # where and when the prices came from
    prices = load_prices(path)
    assert prices, "expected the verified Claude list prices"
    for name, p in prices.items():
        values = p.values() if isinstance(p, dict) else p
        assert all(float(v) > 0 for v in values), name
