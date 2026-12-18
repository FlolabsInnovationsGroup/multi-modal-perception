"""min_max_tokens and reasoning_effort reach the request body."""
import json

import httpx

from flobench.config import load_settings
from flobench.llm import LiteLLMClient


def _capture(settings):
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.update(json.loads(request.content))
        return httpx.Response(200, json={"model": "m", "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
                                         "usage": {"prompt_tokens": 1, "completion_tokens": 1}})

    client = LiteLLMClient(settings, transport=httpx.MockTransport(handler))
    client.chat("m", [{"role": "user", "content": "hi"}], max_tokens=100)
    return seen


def test_defaults_leave_the_request_unchanged(tmp_path):
    seen = _capture(load_settings(tmp_path / "none.yaml"))
    assert seen["max_tokens"] == 100 and "reasoning_effort" not in seen


def test_floor_and_effort_apply(tmp_path, monkeypatch):
    monkeypatch.setenv("FLOBENCH_MIN_MAX_TOKENS", "2000")
    monkeypatch.setenv("FLOBENCH_REASONING_EFFORT", "low")
    seen = _capture(load_settings(tmp_path / "none.yaml"))
    assert seen["max_tokens"] == 2000 and seen["reasoning_effort"] == "low"


def test_request_app_is_sent_as_metadata(tmp_path, monkeypatch):
    monkeypatch.setenv("FLOBENCH_REQUEST_APP", "flobench")
    seen = _capture(load_settings(tmp_path / "none.yaml"))
    assert seen["metadata"] == {"app": "flobench"}


def test_max_tokens_floor_and_ceiling():
    from flobench.llm import _clamp_tokens
    assert _clamp_tokens(2000, 16000, 0) == 16000
    assert _clamp_tokens(12000, 2000, 4000) == 4000
    assert _clamp_tokens(1000, 0, 4000) == 1000
