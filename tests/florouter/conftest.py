"""Test harness: a FloRouter app wired to a fake LiteLLM proxy and a fake classifier.

No test here calls a real model. `FakeUpstream` stands in for everything
FloRouter talks to over HTTP and records each call so tests can assert on it.
"""
from __future__ import annotations

import asyncio
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

import httpx
import pytest
import yaml
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from florouter.app import create_app  # noqa: E402
from florouter.decision_log import read_records  # noqa: E402
from florouter.settings import Settings  # noqa: E402

CHEAP, MID, STRONG = "cloud/cheap", "cloud/mid", "cloud/strong"
LOCAL_SMALL, LOCAL_VISION = "local/small", "local/vision"
CLASSIFIER_MODEL = "qwen-test"

POOL = {
    "version": "test-pool",
    "models": [
        {"name": CHEAP, "tags": [], "context_window": 8000},
        {"name": MID, "tags": ["vision"], "context_window": 32000},
        {"name": STRONG, "tags": ["vision"], "context_window": 128000},
        {"name": LOCAL_SMALL, "tags": ["local"], "context_window": 8000},
        {"name": LOCAL_VISION, "tags": ["local", "vision"], "context_window": 16000},
    ],
}

RULES = {
    "version": "test-rules",
    "rules": [
        {"id": "private_local_only", "description": "Private requests go only to local models.",
         "when": "private", "require_tag": "local", "always_enforced": True},
        {"id": "vision_required", "description": "Image input needs a vision model.",
         "when": "has_image", "require_tag": "vision"},
        {"id": "context_window", "description": "The request must fit the context window.",
         "when": "always", "require": "fits_context"},
    ],
}

POLICY = {
    "version": "test-policy",
    "default_model": STRONG,
    "bypass": False,
    "quality_bar": 0.85,
    "staleness_days": 30,
    "confidence_threshold": 0.6,
    "difficulties": ["easy", "hard"],
    "app_label_difficulty": "hard",
    "task_types": {
        "summarise": "Condense text.",
        "code_review": "Review code.",
        "extraction": "Pull fields out of text.",  # deliberately absent from the score table
    },
    "score_table": {"source": "scores.json", "refresh_seconds": 3600},
    "classifier": {
        "enabled": True,
        "base_url": "http://classifier.test/v1",
        "model": CLASSIFIER_MODEL,
        "local": False,
        "timeout_ms": 1000,
    },
    "tokens": {"default_max_output_tokens": 100},
}

# (task, difficulty, model, pass_rate, cost)
SCORES = [
    ("summarise", "easy", CHEAP, 0.90, 0.001),
    ("summarise", "easy", MID, 0.95, 0.003),
    ("summarise", "easy", STRONG, 0.99, 0.010),
    ("summarise", "easy", LOCAL_SMALL, 0.70, 0.0005),
    ("summarise", "easy", LOCAL_VISION, 0.90, 0.004),
    ("summarise", "hard", CHEAP, 0.60, 0.002),
    ("summarise", "hard", MID, 0.88, 0.006),
    ("summarise", "hard", STRONG, 0.97, 0.020),
    ("summarise", "hard", LOCAL_SMALL, 0.40, 0.001),
    ("summarise", "hard", LOCAL_VISION, 0.70, 0.008),
    ("code_review", "easy", CHEAP, 0.80, 0.001),
    ("code_review", "easy", MID, 0.90, 0.004),
    ("code_review", "easy", STRONG, 0.98, 0.012),
    ("code_review", "hard", CHEAP, 0.50, 0.002),
    ("code_review", "hard", MID, 0.70, 0.008),
    ("code_review", "hard", STRONG, 0.84, 0.024),
]


def score_rows(age_days: float = 1, overrides: Optional[dict] = None) -> list[dict]:
    """The test score table. `overrides` maps a model name to an age in days."""
    now = datetime.now(timezone.utc)
    rows = []
    for task, difficulty, model, pass_rate, cost in SCORES:
        age = (overrides or {}).get(model, age_days)
        rows.append({
            "task_type": task, "difficulty": difficulty, "model": model, "model_version": "v1",
            "pass_rate": pass_rate, "n_items": 50, "cost_per_request_usd": cost,
            "latency_p50_ms": 500, "latency_p95_ms": 900, "grader": "test",
            "tested_at": (now - timedelta(days=age)).isoformat(),
        })
    return rows


def deep_merge(base: dict, changes: dict) -> dict:
    out = dict(base)
    for key, value in changes.items():
        out[key] = deep_merge(out[key], value) if isinstance(value, dict) and isinstance(out.get(key), dict) else value
    return out


class FakeUpstream:
    """Stands in for the LiteLLM proxy, the classifier endpoint and JEV."""

    def __init__(self) -> None:
        self.chat_calls: list[dict[str, Any]] = []
        self.classifier_calls: list[dict[str, Any]] = []
        self.jev_calls: list[dict[str, Any]] = []
        self.classifier_reply: str = '{"task_type": "summarise", "difficulty": "easy", "confidence": 0.9}'
        self.classifier_status = 200
        self.classifier_delay = 0.0
        self.classifier_down = False
        self.classifier_logprobs: Optional[dict] = None  # sent as choices[0].logprobs when set
        # Request fields the classifier answers with this status, as a provider without them would.
        self.classifier_rejects: set[str] = set()
        self.classifier_reject_status = 400
        self.classifier_in_flight = 0
        self.classifier_max_in_flight = 0
        self.litellm_down = False
        self.litellm_version = "1.80.0"
        self.failing_models: set[str] = set()
        self.error_status: Optional[int] = None  # force this status from the chat endpoint
        self.last_body: bytes = b""
        self.last_chunks: list[bytes] = []
        self.include_stream_usage = True
        self.send_model_group = True  # LiteLLM names the serving model in a response header

    # --- dispatch ---
    async def handler(self, request: httpx.Request) -> httpx.Response:
        host, path = request.url.host, request.url.path
        if host == "classifier.test" and path == "/v1/chat/completions":
            return await self._classifier(request)
        if host == "litellm.test":
            if self.litellm_down:
                raise httpx.ConnectError("connection refused", request=request)
            if path == "/health/readiness":
                # As LiteLLM 1.108 answers: no version here, only on model responses.
                return httpx.Response(200, json={"status": "healthy", "db": "Not connected"})
            if path == "/v1/chat/completions":
                body = json.loads(request.content)
                if body.get("model") == CLASSIFIER_MODEL:
                    return await self._classifier(request)
                return self._chat(request, body)
            if path.startswith("/jev"):
                self.jev_calls.append({"body": json.loads(request.content), "headers": dict(request.headers)})
                return httpx.Response(200, json={"tier": "premium", "confidence": 0.7})
        return httpx.Response(404, json={"error": "not found"})

    # --- classifier ---
    async def _classifier(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        self.classifier_calls.append({"body": body, "headers": dict(request.headers)})
        if self.classifier_down:
            raise httpx.ConnectError("classifier is down", request=request)
        if self.classifier_rejects & set(body):
            return httpx.Response(self.classifier_reject_status, json={"error": "unsupported parameter"})
        self.classifier_in_flight += 1
        self.classifier_max_in_flight = max(self.classifier_max_in_flight, self.classifier_in_flight)
        try:
            if self.classifier_delay:
                await asyncio.sleep(self.classifier_delay)
        finally:
            self.classifier_in_flight -= 1
        if self.classifier_status != 200:
            return httpx.Response(self.classifier_status, json={"error": "classifier error"})
        choice: dict[str, Any] = {"message": {"role": "assistant", "content": self.classifier_reply}}
        if self.classifier_logprobs is not None:
            choice["logprobs"] = self.classifier_logprobs
        return httpx.Response(200, json={"choices": [choice]})

    # --- LiteLLM chat completions ---
    def _chat(self, request: httpx.Request, body: dict) -> httpx.Response:
        self.chat_calls.append({"body": body, "raw": request.content, "headers": dict(request.headers)})
        if self.error_status:
            self.last_body = json.dumps({"error": {"message": "rate limited", "type": "rate_limit_error"}}).encode()
            return httpx.Response(self.error_status, content=self.last_body,
                                  headers={"content-type": "application/json", "retry-after": "7"})

        # Emulate LiteLLM's client-side fallbacks: try the model, then each fallback in order.
        chain = [body["model"], *body.get("fallbacks", [])]
        answered_by = next((m for m in chain if m not in self.failing_models), None)
        attempted = chain.index(answered_by) if answered_by else len(chain) - 1
        headers = {
            "x-litellm-call-id": "call-123",
            "x-litellm-version": self.litellm_version,
            "x-litellm-attempted-fallbacks": str(attempted),
        }
        if answered_by and self.send_model_group:
            headers["x-litellm-model-group"] = answered_by
        if answered_by is None:
            self.last_body = json.dumps({"error": {"message": "all models failed", "type": "server_error"}}).encode()
            return httpx.Response(500, content=self.last_body, headers={**headers, "content-type": "application/json"})

        if body.get("stream"):
            # The provider reports its own dated name, as real providers do.
            reported = answered_by.split("/")[-1] + "-2026-01-01"
            events = [
                {"id": "c1", "object": "chat.completion.chunk", "model": reported,
                 "choices": [{"index": 0, "delta": {"role": "assistant", "content": "Hel"}}]},
                {"id": "c1", "object": "chat.completion.chunk", "model": reported,
                 "choices": [{"index": 0, "delta": {"content": "lo"}, "finish_reason": "stop"}]},
            ]
            if self.include_stream_usage:
                events.append({"id": "c1", "object": "chat.completion.chunk", "model": reported, "choices": [],
                               "usage": {"prompt_tokens": 11, "completion_tokens": 2, "total_tokens": 13}})
            wire = b"".join(b"data: " + json.dumps(e).encode() + b"\n\n" for e in events) + b"data: [DONE]\n\n"
            # Cut the stream at awkward places so an SSE line spans two chunks.
            self.last_chunks = [wire[:37], wire[37:150], wire[150:]]

            async def stream():
                for chunk in self.last_chunks:
                    yield chunk

            return httpx.Response(200, content=stream(), headers={**headers, "content-type": "text/event-stream"})

        payload = {
            "id": "chatcmpl-1", "object": "chat.completion",
            "model": answered_by.split("/")[-1] + "-2026-01-01",
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "Hello from the model"},
                         "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 11, "completion_tokens": 5, "total_tokens": 16},
        }
        self.last_body = json.dumps(payload, separators=(", ", ": ")).encode()
        return httpx.Response(200, content=self.last_body,
                              headers={**headers, "content-type": "application/json",
                                       "x-litellm-response-cost": "0.000123"})


class Harness:
    def __init__(self, tmp_path: Path, **settings_overrides: Any) -> None:
        self.config_dir = tmp_path / "config"
        self.data_dir = tmp_path / "data"
        self.config_dir.mkdir()
        self.policy = dict(POLICY)
        self.rules = dict(RULES)
        self.pool = dict(POOL)
        self._write("policy.yaml", self.policy)
        self._write("rules.yaml", self.rules)
        self._write("pool.yaml", self.pool)
        self.scores_path = self.config_dir / "scores.json"
        self.scores_path.write_text(json.dumps(score_rows()), encoding="utf-8")
        self.upstream = FakeUpstream()
        settings = {
            "config_dir": self.config_dir,
            "data_dir": self.data_dir,
            "litellm_base_url": "http://litellm.test",
            "litellm_api_key": "sk-litellm-service",
            "upstream_key_mode": "service",
            "app_keys": {"key-flobrain": "flobrain", "key-n8n": "n8n"},
            "config_check_seconds": 0,
        }
        settings.update(settings_overrides)
        self.data_dir = Path(settings["data_dir"])
        self.app = create_app(Settings(**settings), transport=httpx.MockTransport(self.upstream.handler))
        self.state = self.app.state.florouter
        self.client = TestClient(self.app)

    def _write(self, name: str, data: dict) -> None:
        (self.config_dir / name).write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")

    # --- config edits ---
    def set_policy(self, **changes: Any) -> None:
        self.policy = deep_merge(self.policy, changes)
        self._write("policy.yaml", self.policy)
        assert self.state.config_store.reload(), self.state.config_store.last_error

    def set_pool(self, models: list[dict]) -> None:
        self.pool = {"version": "test-pool-2", "models": models}
        self._write("pool.yaml", self.pool)
        assert self.state.config_store.reload(), self.state.config_store.last_error

    def set_scores(self, rows: list[dict]) -> bool:
        self.scores_path.write_text(json.dumps(rows), encoding="utf-8")
        return self.refresh_scores()

    def refresh_scores(self) -> bool:
        return self.client.portal.call(self.state.scores.refresh)

    # --- requests ---
    def chat(
        self,
        content: Any = "Summarise this note for me.",
        *,
        model: str = "auto",
        metadata: Optional[dict] = None,
        key: Optional[str] = "key-flobrain",
        messages: Optional[list] = None,
        **extra: Any,
    ) -> httpx.Response:
        meta = {"app": "flobrain"}
        if metadata is not None:
            meta = metadata
        body = {"model": model, "messages": messages or [{"role": "user", "content": content}], **extra}
        if meta:
            body["metadata"] = meta
        headers = {"authorization": f"Bearer {key}"} if key else {}
        return self.client.post("/v1/chat/completions", json=body, headers=headers)

    def labelled(self, task: str = "summarise", difficulty: Optional[str] = "easy", **kwargs: Any) -> httpx.Response:
        """A request where the app sends the task label, so no classifier call is made."""
        meta = {"app": "flobrain", "task_type": task, **kwargs.pop("metadata", {})}
        if difficulty:
            meta["difficulty"] = difficulty
        return self.chat(metadata=meta, **kwargs)

    # --- inspection ---
    @property
    def log_path(self) -> Path:
        return self.data_dir / "decision_log.jsonl"

    def records(self) -> list[dict]:
        return read_records(self.log_path) if self.log_path.exists() else []

    def last_record(self) -> dict:
        return self.records()[-1]

    def sent(self) -> dict:
        """The body of the last request FloRouter sent to LiteLLM."""
        return self.upstream.chat_calls[-1]["body"]


@pytest.fixture
def make_harness(tmp_path):
    """Build a harness with custom settings. Each one is closed after the test."""
    opened: list[Harness] = []

    def build(subdir: str = "h", **settings_overrides: Any) -> Harness:
        base = tmp_path / subdir
        base.mkdir()
        harness = Harness(base, **settings_overrides)
        harness.client.__enter__()
        opened.append(harness)
        return harness

    yield build
    for harness in opened:
        harness.client.__exit__(None, None, None)


@pytest.fixture
def h(make_harness) -> Harness:
    return make_harness()
