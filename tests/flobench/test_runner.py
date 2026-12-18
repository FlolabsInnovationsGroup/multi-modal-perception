"""Live runner: request shape, retries, resume, budget stop, and an end-to-end run."""
from __future__ import annotations

import io
import json
from dataclasses import replace

import httpx
import pytest

from flobench.llm import LiteLLMClient
from flobench.runner import Runner, latest_results, read_results


class FakeProxy:
    """An httpx handler standing in for LiteLLM: answers 'Paris', costs $0.01 per call."""

    def __init__(self, answer="Paris", cost="0.01", fail_first=0, status=503):
        self.answer, self.cost, self.fail_first, self.status = answer, cost, fail_first, status
        self.calls: list[dict] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        self.calls.append({"body": body, "headers": dict(request.headers), "url": str(request.url)})
        if len(self.calls) <= self.fail_first:
            return httpx.Response(self.status, json={"error": {"message": "overloaded"}})
        headers = {"x-litellm-response-cost": self.cost} if self.cost is not None else {}
        return httpx.Response(200, headers=headers, json={
            "model": body["model"] + "-2026-01-01",
            "choices": [{"message": {"role": "assistant", "content": self.answer}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 11, "completion_tokens": 2},
        })


def make_runner(settings, tmp_path, proxy, **kw):
    client = LiteLLMClient(settings, transport=httpx.MockTransport(proxy))
    return Runner(settings, client, tmp_path / "run", out=io.StringIO(), **kw), client


def qa_items(fixture_items):
    return [i for i in fixture_items if i.grader["type"] == "exact"]


def test_request_shape_and_record(settings, tmp_path, fixture_items, monkeypatch):
    monkeypatch.setenv("FLOBENCH_TEST_KEY", "sk-test-123")
    settings = replace(settings, api_key_env="FLOBENCH_TEST_KEY", temperature=0.0)
    proxy = FakeProxy()
    runner, _ = make_runner(settings, tmp_path, proxy)
    item = next(i for i in fixture_items if i.id == "qa-e-t-001")
    s = runner.run([item], ["openai/gpt-x"])
    assert s.attempted == 1 and s.passed == 1
    call = proxy.calls[0]
    assert call["url"] == "http://proxy.test/v1/chat/completions"
    assert call["headers"]["authorization"] == "Bearer sk-test-123"
    assert call["body"]["temperature"] == 0.0 and call["body"]["max_tokens"] == item.max_tokens
    assert call["body"]["messages"] == [{"role": "user", "content": item.prompt}]
    rec = read_results(tmp_path / "run")[0]
    for key in ("model", "model_version", "item_id", "task_type", "difficulty", "case_class", "edge_kind", "split",
                "repeat", "response", "passed", "reason", "grader_error", "tokens_in", "tokens_out", "cost_usd",
                "latency_ms", "http_status", "error", "source"):
        assert key in rec
    assert rec["model_version"] == "openai/gpt-x-2026-01-01"
    assert rec["cost_usd"] == pytest.approx(0.01) and rec["tokens_in"] == 11 and rec["http_status"] == 200
    assert "sk-test-123" not in (tmp_path / "run" / "results.jsonl").read_text(encoding="utf-8")
    assert "sk-test-123" not in (tmp_path / "run" / "run.json").read_text(encoding="utf-8")


def test_transient_errors_retried_twice(settings, tmp_path, fixture_items):
    item = qa_items(fixture_items)[:1]
    proxy = FakeProxy(fail_first=2)
    runner, _ = make_runner(settings, tmp_path, proxy)
    runner.run(item, ["m"])
    rec = read_results(tmp_path / "run")[0]
    assert rec["passed"] and rec["attempts"] == 3 and not rec["error"]

    proxy = FakeProxy(fail_first=5)
    runner, _ = make_runner(settings, tmp_path / "b", proxy)
    runner.run(item, ["m"])
    rec = read_results(tmp_path / "b" / "run")[0]
    assert not rec["passed"] and rec["error"].startswith("HTTP 503") and rec["attempts"] == 3
    assert len(proxy.calls) == 3


def test_non_transient_error_not_retried(settings, tmp_path, fixture_items):
    proxy = FakeProxy(fail_first=9, status=400)
    runner, _ = make_runner(settings, tmp_path, proxy)
    runner.run(qa_items(fixture_items)[:1], ["m"])
    assert len(proxy.calls) == 1
    assert read_results(tmp_path / "run")[0]["http_status"] == 400


def test_resume_skips_finished_pairs(settings, tmp_path, fixture_items):
    items = qa_items(fixture_items)
    proxy = FakeProxy()
    runner, _ = make_runner(settings, tmp_path, proxy)
    s1 = runner.run(items[:2], ["a", "b"])
    assert s1.attempted == 4
    runner2, _ = make_runner(settings, tmp_path, proxy)
    s2 = runner2.run(items, ["a", "b"], repeats=1)
    assert s2.skipped_done == 4 and s2.attempted == 2 * len(items) - 4
    assert len(proxy.calls) == 2 * len(items)
    runner3, _ = make_runner(settings, tmp_path, proxy)
    assert runner3.run(items, ["a", "b"]).attempted == 0
    keys = latest_results(read_results(tmp_path / "run"))
    assert len(keys) == 2 * len(items)


def test_retry_errors_redoes_only_errored(settings, tmp_path, fixture_items):
    items = qa_items(fixture_items)[:2]
    runner, _ = make_runner(settings, tmp_path, FakeProxy(fail_first=3))  # first item fails all 3 attempts
    runner.run(items, ["m"])
    recs = read_results(tmp_path / "run")
    assert sum(1 for r in recs if r["error"]) == 1
    proxy = FakeProxy()
    runner, _ = make_runner(settings, tmp_path, proxy, retry_errors=True)
    s = runner.run(items, ["m"])
    assert s.attempted == 1 and len(proxy.calls) == 1
    latest = latest_results(read_results(tmp_path / "run"))
    assert all(not r["error"] for r in latest.values())


def test_retry_errors_also_redoes_grader_errors(settings, tmp_path, fixture_items):
    item = next(i for i in fixture_items if i.id == "writing-e-t-005")  # all(constraints, judge)
    answer = "Hi Sam, can we move to Thursday at 10? Thanks"

    class JudgeDownProxy(FakeProxy):
        def __call__(self, request):
            if json.loads(request.content)["model"] == settings.judge_model:
                self.calls.append({"body": json.loads(request.content)})
                return httpx.Response(400, json={"error": {"message": "judge unavailable"}})
            return super().__call__(request)

    runner, _ = make_runner(settings, tmp_path, JudgeDownProxy(answer=answer))
    runner.run([item], ["m"])
    (first,) = read_results(tmp_path / "run")
    assert first["grader_error"] and not first["error"] and not first["passed"]
    # Without --retry-errors a grader error is a finished result.
    proxy = FakeProxy(answer=answer)
    runner, _ = make_runner(settings, tmp_path, proxy)
    assert runner.run([item], ["m"]).attempted == 0 and not proxy.calls
    # With it, the result is redone (the judge now answers) and the new line wins.

    class JudgeUpProxy(FakeProxy):
        def __call__(self, request):
            body = json.loads(request.content)
            if body["model"] == settings.judge_model:
                self.calls.append({"body": body})
                return httpx.Response(200, json={"model": body["model"], "usage": {},
                                                 "choices": [{"message": {"content": "1: yes\n2: yes"}}]})
            return super().__call__(request)

    runner, _ = make_runner(settings, tmp_path, JudgeUpProxy(answer=answer), retry_errors=True)
    s = runner.run([item], ["m"])
    assert s.attempted == 1
    (latest,) = latest_results(read_results(tmp_path / "run")).values()
    assert latest["passed"] and not latest["grader_error"]
    runner, _ = make_runner(settings, tmp_path, FakeProxy(answer=answer), retry_errors=True)
    assert runner.run([item], ["m"]).attempted == 0  # nothing left to redo


def test_budget_stops_cleanly_and_resume_respects_it(settings, tmp_path, fixture_items):
    items = [i for i in fixture_items if i.grader["type"] in ("exact", "number")]  # 8 items
    proxy = FakeProxy(cost="0.01")
    runner, _ = make_runner(settings, tmp_path, proxy, max_usd=0.035, concurrency=1)
    s = runner.run(items, ["m"])
    assert s.stopped_on_budget and s.attempted == 4 and s.not_run_budget == len(items) - 4
    assert len(read_results(tmp_path / "run")) == 4
    meta = json.loads((tmp_path / "run" / "run.json").read_text(encoding="utf-8"))
    assert meta["status"] == "stopped_budget" and meta["spent_usd"] == pytest.approx(0.04)
    # Same cap again: nothing more is spent.
    runner, _ = make_runner(settings, tmp_path, proxy, max_usd=0.035, concurrency=1)
    s = runner.run(items, ["m"])
    assert s.attempted == 0 and s.stopped_on_budget
    # Raise the cap: the rest runs.
    runner, _ = make_runner(settings, tmp_path, proxy, max_usd=1.0, concurrency=3)
    s = runner.run(items, ["m"])
    assert s.attempted == len(items) - 4 and not s.stopped_on_budget
    assert len(proxy.calls) == len(items)


def test_budget_counts_judge_cost(settings, tmp_path, fixture_items):
    item = next(i for i in fixture_items if i.id == "writing-e-t-005")  # all(constraints, judge)

    class JudgingProxy(FakeProxy):
        def __call__(self, request):
            body = json.loads(request.content)
            if body["model"] == settings.judge_model:
                self.calls.append({"body": body})
                return httpx.Response(200, headers={"x-litellm-response-cost": "0.5"}, json={
                    "model": body["model"], "usage": {},
                    "choices": [{"message": {"content": "1: yes\n2: yes"}, "finish_reason": "stop"}]})
            return super().__call__(request)

    proxy = JudgingProxy(answer="Hi Sam, can we move to Thursday at 10? Thanks")
    runner, _ = make_runner(settings, tmp_path, proxy, max_usd=0.2)
    s = runner.run([item], ["model-under-test"])
    rec = read_results(tmp_path / "run")[0]
    assert rec["passed"] and rec["judge_cost_usd"] == pytest.approx(0.5)
    assert s.stopped_on_budget and s.spent_usd == pytest.approx(0.51)
    judge_call = [c for c in proxy.calls if c["body"]["model"] == settings.judge_model][0]
    assert judge_call["body"]["temperature"] == 0.0
    assert "model-under-test" not in json.dumps(judge_call["body"]["messages"])


def test_end_to_end_against_fake_server(fake_llm_server, settings, tmp_path, fixture_items):
    from florouter.score_table import parse_rows

    from flobench.scores import write_scores

    settings = replace(settings, litellm_base_url=fake_llm_server.base_url, retries=1, temperature=0.0)
    seen_before = len(fake_llm_server.requests)
    items = [i for i in fixture_items if not i.grader["type"] == "all" or i.id.startswith("translation")]
    client = LiteLLMClient(settings)
    runner = Runner(settings, client, tmp_path / "e2e", concurrency=4, out=io.StringIO())
    s = runner.run(items, ["sim/gpt-5", "sim/gemini-flash"], repeats=1)
    client.close()
    assert s.attempted == 2 * len(items) and s.errors == 0
    recs = read_results(tmp_path / "e2e")
    assert len(recs) == 2 * len(items)
    for r in recs:
        assert r["response"].startswith(f"[{r['model']}] Simulated answer")
        assert r["http_status"] == 200 and r["model_version"] == r["model"]
        assert r["latency_ms"] is not None and r["cost_usd"] is None  # the fake sends no cost header
        assert r["tokens_in"] > 0 and r["tokens_out"] > 0 and not r["tokens_estimated"]
        assert r["finish_reason"] == "stop" and r["attempts"] == 1
    sent = fake_llm_server.requests[seen_before:]
    assert len(sent) == 2 * len(items)
    by_id = {i.id: i for i in items}
    assert all(b["temperature"] == 0.0 and b["messages"][-1]["role"] == "user" for b in sent)
    assert {b["messages"][-1]["content"] for b in sent} == {i.prompt for i in by_id.values()}
    out = io.StringIO()
    res = write_scores(tmp_path / "e2e", min_items=1, out=out)
    assert res["rows"]
    rows = parse_rows((tmp_path / "e2e" / "score_table.json").read_text(encoding="utf-8"), is_csv=False)
    assert len(rows) == len(res["rows"])
    assert {r.model for r in rows} == {"sim/gpt-5", "sim/gemini-flash"}
    assert "COSTS ARE MISSING" in out.getvalue()
    # The thin-cell refusal at the default threshold
    res = write_scores(tmp_path / "e2e", min_items=30, out=io.StringIO())
    assert res["rows"] == [] and res["thin"]


def test_cli_run_and_scores_against_fake_server(fake_llm_server, tmp_path):
    import subprocess
    import sys

    from .conftest import FIXTURE_ITEMS, ROOT

    env = {**__import__("os").environ, "FLOBENCH_LITELLM_BASE_URL": fake_llm_server.base_url, "FLOBENCH_RETRY_BACKOFF_S": "0"}
    run_dir = tmp_path / "cli"
    cmd = [sys.executable, "-m", "flobench", "run", "--models", "sim/llama-70b", "--items", str(FIXTURE_ITEMS),
           "--tasks", "qa,reasoning", "--max-usd", "1", "--out", str(run_dir)]
    res = subprocess.run(cmd, cwd=ROOT, env=env, capture_output=True, text=True, encoding="utf-8")
    assert res.returncode == 0, res.stdout + res.stderr
    assert "done:" in res.stdout
    res = subprocess.run([sys.executable, "-m", "flobench", "scores", "--run", str(run_dir), "--min-items", "1"],
                         cwd=ROOT, env=env, capture_output=True, text=True, encoding="utf-8")
    assert res.returncode == 0, res.stdout + res.stderr
    assert (run_dir / "score_table.json").exists() and (run_dir / "cells.json").exists()
    res = subprocess.run([sys.executable, "-m", "flobench", "report", "--run", str(run_dir)],
                         cwd=ROOT, env=env, capture_output=True, text=True, encoding="utf-8")
    assert res.returncode == 0 and "CHEAPEST MODEL" in res.stdout
    res = subprocess.run([sys.executable, "-m", "flobench", "estimate", "--models", "sim/llama-70b", "--items",
                          str(FIXTURE_ITEMS), "--tasks", "qa"], cwd=ROOT, env=env, capture_output=True, text=True,
                         encoding="utf-8")
    assert res.returncode == 0 and "plan:" in res.stdout and "estimated total" in res.stdout
