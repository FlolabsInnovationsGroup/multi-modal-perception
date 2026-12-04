"""Item loading, schema checks, the held-out split and `python -m flobench validate`."""
from __future__ import annotations

import hashlib
import io
import json
import subprocess
import sys
from pathlib import Path

from flobench.items import load_items, select, split_of
from flobench.validate import run_validate

from .conftest import FIXTURE_ITEMS, ROOT

GOOD = {
    "id": "qa-e-t-001", "task_type": "qa", "difficulty": "easy", "case_class": "typical", "edge_kind": None,
    "source": "synthetic", "prompt": "Capital of France? Reply with the name only.", "system": None, "max_tokens": 50,
    "grader": {"type": "exact", "answers": ["Paris"]}, "reference": "Paris", "wrong": "Lyon", "tags": [], "notes": "",
}


def write(path: Path, rows: list) -> Path:
    path.write_text("".join((r if isinstance(r, str) else json.dumps(r, ensure_ascii=False)) + "\n" for r in rows),
                    encoding="utf-8")
    return path


def validate_text(paths) -> tuple[int, str]:
    buf = io.StringIO()
    code = run_validate(paths, out=buf, workers=2)
    return code, buf.getvalue()


def test_fixture_bank_is_valid_with_summary_lines():
    code, out = validate_text([FIXTURE_ITEMS])
    assert code == 0, out
    assert "36 valid item(s) in 9 file(s); 0 problem(s)" in out
    assert "code.jsonl: 4 valid item(s) [easy/typical=1, easy/edge=1, hard/typical=1, hard/edge=1]" in out


def test_four_fixture_items_per_grader_type(fixture_items):
    from collections import Counter

    files = Counter(p.stem for p in FIXTURE_ITEMS.glob("*.jsonl") for _ in p.read_text(encoding="utf-8").splitlines())
    assert set(files) == {"exact", "number", "json", "regex", "contains", "constraints", "code", "judge", "all"}
    assert all(n == 4 for n in files.values())


def test_each_bad_item_reported_with_file_and_line(tmp_path):
    bad_edge = dict(GOOD, id="qa-e-e-002", case_class="edge")  # edge without edge_kind
    typ_with_kind = dict(GOOD, id="qa-e-t-003", edge_kind="boundary")
    bad_id = dict(GOOD, id="qa-easy-001")
    wrong_letters = dict(GOOD, id="qa-h-t-004")  # says hard, item is easy
    bad_vocab = dict(GOOD, id="qa-e-t-005", task_type="poetry")
    extra = dict(GOOD, id="qa-e-t-006", grade="oops")
    ref_fails = dict(GOOD, id="qa-e-t-007", reference="Lyon")
    wrong_passes = dict(GOOD, id="qa-e-t-008", wrong="paris!")
    bad_grader = dict(GOOD, id="qa-e-t-009", grader={"type": "number", "answer": 3, "tolerence": 1})
    judge_selftest = dict(GOOD, id="qa-e-t-010", grader={"type": "all", "graders": [
        {"type": "constraints", "max_words": 5}, {"type": "judge", "rubric": ["ok?"]}]})
    path = write(tmp_path / "qa.jsonl", [
        GOOD, bad_edge, typ_with_kind, bad_id, wrong_letters, bad_vocab, extra, ref_fails, wrong_passes,
        bad_grader, judge_selftest, "{not json", dict(GOOD), "",
    ])
    code, out = validate_text([path])
    assert code == 1
    expect = {
        2: "edge_kind is missing",
        3: "edge_kind 'boundary' is set",
        4: "does not match <task>-<e|h>-<t|e>-<NNN>",
        5: "difficulty letter",
        6: "task_type 'poetry'",
        7: "grade: unknown field",
        8: "reference FAILS",
        9: "wrong PASSES",
        10: "unknown field 'tolerence'",
        11: 'set "selftest": false',
        12: "invalid JSON",
        13: "duplicate id",
        14: "blank line",
    }
    for line, needle in expect.items():
        hits = [ln for ln in out.splitlines() if f"qa.jsonl:{line}" in ln and needle in ln]
        assert hits, f"line {line}: {needle!r} not reported in:\n{out}"
    assert "qa.jsonl:1 " not in out and "qa.jsonl:1:" not in out
    assert "1 valid item(s)" in out


def test_task_type_must_match_file_name(tmp_path):
    path = write(tmp_path / "reasoning.jsonl", [GOOD])
    code, out = validate_text([path])
    assert code == 1 and "expected qa.jsonl" in out


def test_selftest_false_skips_reference_check(tmp_path):
    item = dict(GOOD, selftest=False, reference=None, wrong=None)
    code, out = validate_text([write(tmp_path / "qa.jsonl", [item])])
    assert code == 0, out


def test_bom_and_non_utf8_are_reported(tmp_path):
    p = tmp_path / "qa.jsonl"
    p.write_bytes(b"\xef\xbb\xbf" + json.dumps(GOOD).encode() + b"\n")
    code, out = validate_text([p])
    assert code == 1 and "byte-order mark" in out
    p.write_bytes(b"\xff\xfe\x00bad")
    code, out = validate_text([p])
    assert code == 1 and "not UTF-8" in out


def test_validate_cli_takes_paths_and_exits_nonzero(tmp_path):
    good = write(tmp_path / "qa.jsonl", [GOOD])
    bad = write(tmp_path / "reasoning.jsonl", [dict(GOOD, id="reasoning-e-t-001", task_type="reasoning",
                                                     grader={"type": "number", "answer": 1}, reference="2", wrong="1")])
    run = lambda *paths: subprocess.run([sys.executable, "-m", "flobench", "validate", *map(str, paths)],
                                        cwd=ROOT, capture_output=True, text=True, encoding="utf-8")
    ok = run(good)
    assert ok.returncode == 0, ok.stdout + ok.stderr
    assert "qa.jsonl: 1 valid item(s)" in ok.stdout
    res = run(good, bad)
    assert res.returncode == 1
    assert "reasoning.jsonl:1 [reasoning-e-t-001]" in res.stdout and "reference FAILS" in res.stdout


# ------------------------------------------------------------------ held-out split

def test_split_matches_the_spec_formula():
    for i in range(500):
        item_id = f"qa-e-t-{i:03d}"
        want = "heldout" if int(hashlib.sha256(item_id.encode()).hexdigest()[:8], 16) % 5 == 0 else "dev"
        assert split_of(item_id) == want


def test_split_is_stable_and_about_one_fifth():
    # Pinned values: if these change, every past score table's split changes with them.
    ids = [f"reasoning-h-t-{i:03d}" for i in range(1000)]
    first = [split_of(i) for i in ids]
    assert first == [split_of(i) for i in ids]
    share = first.count("heldout") / len(ids)
    assert 0.15 < share < 0.25
    pinned = {i: split_of(i) for i in ("qa-e-t-001", "qa-e-t-002", "code_generation-h-e-007", "writing-e-e-008")}
    assert pinned == {i: ("heldout" if int(hashlib.sha256(i.encode()).hexdigest()[:8], 16) % 5 == 0 else "dev")
                      for i in pinned}


def test_select_filters_and_limits_per_cell(fixture_items):
    dev = select(fixture_items, split="dev")
    held = select(fixture_items, split="heldout")
    assert len(dev) + len(held) == len(fixture_items)
    assert all(i.split == "heldout" for i in held)
    lim = select(fixture_items, tasks=["code_generation"], limit=1)
    assert {(i.task_type, i.difficulty) for i in lim} == {("code_generation", "easy"), ("code_generation", "hard")}
    assert len(lim) == 2


def test_load_items_from_dir(fixture_items):
    assert len(fixture_items) == 36
    res = load_items(items_dir=FIXTURE_ITEMS)
    assert all(li.line >= 1 for li in res.items)


def test_missing_file_is_a_problem_and_does_not_fall_back_to_the_bank(tmp_path):
    code, out = validate_text([tmp_path / "nope.jsonl"])
    assert code == 1 and "file not found" in out and "0 valid item(s) in 1 file(s)" in out
