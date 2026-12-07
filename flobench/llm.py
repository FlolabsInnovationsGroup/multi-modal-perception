"""Calls to the LiteLLM proxy (OpenAI-style /v1/chat/completions).

Cost comes from LiteLLM's `x-litellm-response-cost` header, tokens from `usage`,
latency from the client clock. The proxy key is sent as a bearer token and is
redacted from every error message this module produces.
"""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from typing import Any, Optional

import httpx

from flobench.config import Settings
from flobench.graders import JudgeReply

TRANSIENT_STATUS = {408, 409, 425, 429, 500, 502, 503, 504, 529}
COST_HEADER = "x-litellm-response-cost"


@dataclass
class ChatResult:
    text: Optional[str] = None
    model_version: str = ""
    tokens_in: Optional[int] = None
    tokens_out: Optional[int] = None
    cost_usd: Optional[float] = None
    latency_ms: Optional[int] = None
    http_status: Optional[int] = None
    finish_reason: Optional[str] = None
    error: Optional[str] = None
    attempts: int = 0
    extra: dict[str, Any] = field(default_factory=dict)


def _content_text(content: Any) -> Optional[str]:
    if content is None:
        return None
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = [str(p.get("text", "")) for p in content if isinstance(p, dict) and p.get("type") in (None, "text")]
        return "".join(parts)
    return str(content)


class LiteLLMClient:
    """Thread-safe synchronous client (one httpx.Client shared by worker threads)."""

    def __init__(self, settings: Settings, transport: Optional[httpx.BaseTransport] = None) -> None:
        self.settings = settings
        self._key = settings.api_key()
        headers = {"Content-Type": "application/json"}
        if self._key:
            headers["Authorization"] = f"Bearer {self._key}"
        self._http = httpx.Client(
            headers=headers,
            timeout=httpx.Timeout(settings.request_timeout_s, connect=15.0),
            transport=transport,
        )
        self._sleep = time.sleep
        self._lock = threading.Lock()

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> "LiteLLMClient":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    def redact(self, text: str) -> str:
        if self._key and self._key in text:
            text = text.replace(self._key, "***")
        return text

    def chat(
        self,
        model: str,
        messages: list[dict[str, str]],
        *,
        max_tokens: int,
        temperature: Optional[float] = None,
    ) -> ChatResult:
        body = {
            "model": model,
            "messages": messages,
            "temperature": self.settings.temperature if temperature is None else temperature,
            "max_tokens": _clamp_tokens(max_tokens, self.settings.min_max_tokens, self.settings.max_max_tokens),
        }
        if self.settings.reasoning_effort:
            body["reasoning_effort"] = self.settings.reasoning_effort
        if self.settings.request_app:
            body["metadata"] = {"app": self.settings.request_app}
        url = self.settings.chat_url()
        result = ChatResult()
        attempts_allowed = 1 + max(0, self.settings.retries)
        for attempt in range(1, attempts_allowed + 1):
            result = ChatResult(attempts=attempt)
            retry_after: Optional[float] = None
            t0 = time.monotonic()
            try:
                resp = self._http.post(url, json=body)
            except httpx.TransportError as exc:  # connect/read errors and timeouts
                result.error = self.redact(f"{type(exc).__name__}: {exc}")[:500]
                transient = True
            else:
                result.latency_ms = int(round((time.monotonic() - t0) * 1000))
                result.http_status = resp.status_code
                cost = resp.headers.get(COST_HEADER)
                if cost is not None:
                    try:
                        result.cost_usd = float(cost)
                    except ValueError:
                        result.cost_usd = None
                if resp.status_code == 200:
                    try:
                        data = resp.json()
                        choice = (data.get("choices") or [{}])[0]
                        msg = choice.get("message") or {}
                        result.text = _content_text(msg.get("content"))
                        result.finish_reason = choice.get("finish_reason")
                        result.model_version = str(data.get("model") or "")
                        usage = data.get("usage") or {}
                        result.tokens_in = usage.get("prompt_tokens")
                        result.tokens_out = usage.get("completion_tokens")
                        if result.text is None:
                            result.error = "response has no message content"
                        return result
                    except (ValueError, AttributeError, IndexError, TypeError) as exc:
                        result.error = f"malformed response: {type(exc).__name__}"
                        return result
                detail = self.redact(resp.text or "")[:500]
                result.error = f"HTTP {resp.status_code}: {detail}"
                transient = resp.status_code in TRANSIENT_STATUS
                ra = resp.headers.get("retry-after")
                if ra:
                    try:
                        retry_after = min(30.0, float(ra))
                    except ValueError:
                        retry_after = None
            if not transient or attempt == attempts_allowed:
                return result
            wait = retry_after if retry_after is not None else self.settings.retry_backoff_s * attempt
            if wait > 0:
                self._sleep(wait)
        return result

    def judge(self, judge_model: str, messages: list[dict[str, str]], max_tokens: int) -> JudgeReply:
        """The judge grader's transport: temperature 0, raises on failure."""
        res = self.chat(judge_model, messages, max_tokens=max_tokens, temperature=0.0)
        if res.error or res.text is None:
            raise RuntimeError(res.error or "judge returned no text")
        return JudgeReply(text=res.text, cost_usd=res.cost_usd, model_version=res.model_version)


def _clamp_tokens(requested: int, floor: int, ceiling: int) -> int:
    """Raise to the run's floor, then cap at the model's output limit when one is set."""
    value = max(requested, floor)
    return min(value, ceiling) if ceiling else value
