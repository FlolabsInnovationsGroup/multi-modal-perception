"""A small async client for FloRouter.

FloOrch never talks to a model provider and holds no provider key. It sends
every call to FloRouter with `model: "auto"` and the subtask's task type and
difficulty in `metadata`; FloRouter picks the model from FloBench's scores and
calls it through LiteLLM. The only secret here is FloRouter's app key.
"""
from __future__ import annotations

import json
import os
import re
import time
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional, Protocol

import httpx

DEFAULT_URL = "http://127.0.0.1:8300"
APP = "flobrain"
# The trace id of the request that is being answered (baseline rule 9: one trace id, end to end). The pipeline sets it once
# and it rides along with every call. A context variable, so that requests that run side by side each keep their own.
TRACE_ID: ContextVar[str] = ContextVar("floorch_trace_id", default="")


@dataclass
class CallResult:
    text: str
    model: Optional[str] = None          # x-florouter-model: the model that answered
    cause: Optional[str] = None          # x-florouter-cause: why FloRouter chose it
    task_type: Optional[str] = None      # the label FloRouter used
    difficulty: Optional[str] = None
    tokens_in: int = 0
    tokens_out: int = 0
    cost_usd: Optional[float] = None     # what LiteLLM says the call cost
    latency_ms: int = 0
    finish_reason: Optional[str] = None
    error: Optional[str] = None
    extra: dict[str, Any] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return self.error is None and bool(self.text.strip())


class Router(Protocol):
    """What the orchestrator needs from FloRouter. Tests pass a fake."""

    async def chat(
        self, messages: list[dict], *, mode: str, task_type: Optional[str], difficulty: Optional[str],
        max_tokens: int,
    ) -> CallResult: ...

    async def suggest(self, task_type: str, difficulty: str, mode: str) -> Optional[dict]: ...


def load_app_key() -> str:
    """FloRouter's key for the flobrain app: FLOROUTER_KEY, else FLOROUTER_APP_KEYS
    (JSON), else the FLOROUTER_ENV_FILE that holds a FLOROUTER_APP_KEYS line."""
    if os.environ.get("FLOROUTER_KEY"):
        return os.environ["FLOROUTER_KEY"]
    raw = os.environ.get("FLOROUTER_APP_KEYS")
    if not raw and os.environ.get("FLOROUTER_ENV_FILE"):
        text = Path(os.environ["FLOROUTER_ENV_FILE"]).read_text(encoding="utf-8")
        match = re.search(r"FLOROUTER_APP_KEYS='(\{.*?\})'", text)
        raw = match.group(1) if match else None
    if not raw:
        raise SystemExit("No FloRouter key: set FLOROUTER_KEY, FLOROUTER_APP_KEYS or FLOROUTER_ENV_FILE.")
    return json.loads(raw)[APP]


class FloRouterClient:
    def __init__(self, base_url: str = DEFAULT_URL, key: Optional[str] = None, timeout: float = 180.0) -> None:
        self.base_url = base_url.rstrip("/")
        self._headers = {"Authorization": f"Bearer {key or load_app_key()}"}
        self._http = httpx.AsyncClient(timeout=timeout)
        self._suggest_cache: dict[tuple, Optional[dict]] = {}

    async def close(self) -> None:
        await self._http.aclose()

    async def chat(self, messages, *, mode, task_type, difficulty, max_tokens, private: bool = False) -> CallResult:
        """`private` keeps the request on FloLabs hardware: FloRouter refuses it if no model there can serve it."""
        meta: dict[str, Any] = {"app": APP, "mode": mode}
        if private:
            meta["private"] = True
        if TRACE_ID.get():                   # FloRouter does not read it: it goes on to LiteLLM with the rest of the metadata
            meta["trace_id"] = TRACE_ID.get()
        if task_type:
            meta["task_type"] = task_type
            if difficulty:
                meta["difficulty"] = difficulty
        body = {"model": "auto", "messages": messages, "metadata": meta, "max_tokens": max_tokens}
        started = time.perf_counter()
        try:
            resp = await self._http.post(f"{self.base_url}/v1/chat/completions", headers=self._headers, json=body)
        except httpx.HTTPError as exc:
            return CallResult(text="", error=f"{type(exc).__name__}: {exc}",
                              latency_ms=int((time.perf_counter() - started) * 1000))
        latency = int((time.perf_counter() - started) * 1000)
        h = resp.headers
        result = CallResult(
            text="", model=h.get("x-florouter-model"), cause=h.get("x-florouter-cause"),
            task_type=h.get("x-florouter-task-type"), difficulty=h.get("x-florouter-difficulty"),
            latency_ms=latency,
        )
        cost = h.get("x-litellm-response-cost")
        if cost:
            try:
                result.cost_usd = float(cost)
            except ValueError:
                pass
        try:
            data = resp.json()
        except ValueError:
            result.error = f"HTTP {resp.status_code}: response was not JSON"
            return result
        if resp.status_code >= 400:
            message = (data.get("error") or {}).get("message") if isinstance(data, dict) else None
            result.error = f"HTTP {resp.status_code}: {message or str(data)[:200]}"
            return result
        usage = data.get("usage") or {}
        result.tokens_in = int(usage.get("prompt_tokens") or 0)
        result.tokens_out = int(usage.get("completion_tokens") or 0)
        choice = (data.get("choices") or [{}])[0]
        result.finish_reason = choice.get("finish_reason")
        result.text = (choice.get("message") or {}).get("content") or ""
        if not result.text.strip():
            result.error = f"empty answer (finish_reason={result.finish_reason})"
        return result

    async def suggest(self, task_type, difficulty, mode) -> Optional[dict]:
        """FloRouter's ranking for a cell: says why a model is picked. Calls no model."""
        cache_key = (task_type, difficulty, mode)
        if cache_key not in self._suggest_cache:
            body = {"task_type": task_type, "difficulty": difficulty, "limit": 3,
                    "metadata": {"app": APP, "mode": mode}}
            try:
                resp = await self._http.post(f"{self.base_url}/v1/route/suggest", headers=self._headers, json=body)
                self._suggest_cache[cache_key] = resp.json() if resp.status_code == 200 else None
            except (httpx.HTTPError, ValueError):
                self._suggest_cache[cache_key] = None
        return self._suggest_cache[cache_key]
