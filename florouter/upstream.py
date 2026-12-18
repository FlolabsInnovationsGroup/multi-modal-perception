"""The LiteLLM proxy client. Every model call goes through here (FR-3).

FloRouter holds no provider keys. It sends LiteLLM the chosen model name plus a
`fallbacks` list, and LiteLLM calls the provider and tries the fallbacks in
order when the first model fails.
"""
from __future__ import annotations

import json
from typing import Any, Optional

import httpx

from .settings import Settings

CHAT_PATH = "/v1/chat/completions"
# Upstream headers passed back to the caller as they are.
PASSTHROUGH_PREFIXES = ("x-litellm-", "x-ratelimit-")
PASSTHROUGH_NAMES = {"retry-after"}


class Upstream:
    def __init__(self, client: httpx.AsyncClient, settings: Settings) -> None:
        self._client = client
        self._settings = settings

    def _headers(self, caller_key: Optional[str], request_id: str) -> dict[str, str]:
        headers = {
            "content-type": "application/json",
            # No compression, so bytes can be relayed to the caller untouched.
            "accept-encoding": "identity",
            "x-request-id": request_id,
        }
        key = self._settings.upstream_key(caller_key)
        if key:
            headers["authorization"] = f"Bearer {key}"
        return headers

    async def post(self, payload: bytes, caller_key: Optional[str], request_id: str) -> httpx.Response:
        return await self._client.post(
            self._settings.litellm_base_url + CHAT_PATH,
            content=payload,
            headers=self._headers(caller_key, request_id),
        )

    async def open_stream(self, payload: bytes, caller_key: Optional[str], request_id: str) -> httpx.Response:
        """Start a streaming call. The caller must `aclose()` the response."""
        request = self._client.build_request(
            "POST",
            self._settings.litellm_base_url + CHAT_PATH,
            content=payload,
            headers=self._headers(caller_key, request_id),
        )
        return await self._client.send(request, stream=True)

    async def readiness(self) -> tuple[bool, Optional[str]]:
        """Ask the proxy's readiness endpoint. Returns (reachable, version if it says)."""
        try:
            response = await self._client.get(self._settings.litellm_base_url + "/health/readiness", timeout=3.0)
        except Exception:  # noqa: BLE001 - unreachable is a valid answer here
            return False, None
        if response.status_code != 200:
            return False, None
        try:
            version = response.json().get("litellm_version")
        except ValueError:
            version = None
        return True, version if isinstance(version, str) else None


def passthrough_headers(upstream: httpx.Headers) -> dict[str, str]:
    return {
        name: value
        for name, value in upstream.items()
        if name.lower().startswith(PASSTHROUGH_PREFIXES) or name.lower() in PASSTHROUGH_NAMES
    }


def _tail(name: str) -> str:
    return name.rsplit("/", 1)[-1]


def resolve_served(reported: Optional[str], candidates: list[str]) -> Optional[str]:
    """Map the model name in the response back to one of the models we sent.

    Providers report their own name ("gpt-4o-mini-2024-07-18") for a LiteLLM
    route ("openai/gpt-4o-mini"). The longest candidate that matches wins, so
    "gpt-4o-mini-2024-07-18" maps to gpt-4o-mini, not gpt-4o.
    """
    if not reported:
        return None
    if reported in candidates:
        return reported
    reported_tail = _tail(reported)
    best: Optional[str] = None
    for candidate in candidates:
        tail = _tail(candidate)
        if reported_tail == tail or reported_tail.startswith(tail):
            if best is None or len(tail) > len(_tail(best)):
                best = candidate
    return best or reported


def served_model(headers: httpx.Headers, reported: Optional[str], candidates: list[str]) -> Optional[str]:
    """The model that answered, as a LiteLLM model name where possible.

    LiteLLM names the model group that served the call in x-litellm-model-group,
    which after a fallback is the fallback model. The provider's own name in the
    response body is the second choice.
    """
    group = headers.get("x-litellm-model-group")
    if group and group in candidates:
        return group
    return resolve_served(reported, candidates)


def response_cost(headers: httpx.Headers) -> Optional[float]:
    """What LiteLLM says the call cost, in USD."""
    for name in ("x-litellm-response-cost", "x-litellm-response-cost-original"):
        value = headers.get(name)
        if value is not None:
            try:
                return float(value)
            except ValueError:
                continue
    return None


class StreamSniffer:
    """Reads an SSE stream as it passes, without changing it.

    Picks out the model name and token usage for the decision log, and the
    answer text when the request was sampled for a shadow eval.
    """

    MAX_LINE = 1_000_000

    def __init__(self, capture_text: bool = False, max_chars: int = 20_000) -> None:
        self._buffer = b""
        self._capture = capture_text
        self._max_chars = max_chars
        self._chars = 0
        self.model: Optional[str] = None
        self.usage: Optional[dict[str, Any]] = None
        self.parts: list[str] = []

    def feed(self, chunk: bytes) -> None:
        self._buffer += chunk
        while True:
            newline = self._buffer.find(b"\n")
            if newline < 0:
                if len(self._buffer) > self.MAX_LINE:
                    self._buffer = b""
                return
            line, self._buffer = self._buffer[:newline].strip(), self._buffer[newline + 1:]
            if not line.startswith(b"data:"):
                continue
            data = line[5:].strip()
            if not data or data == b"[DONE]":
                continue
            if self.model is not None and not self._capture and b'"usage"' not in data:
                continue  # nothing left to learn from this chunk
            try:
                event = json.loads(data)
            except ValueError:
                continue
            if not isinstance(event, dict):
                continue
            if self.model is None and isinstance(event.get("model"), str):
                self.model = event["model"]
            if isinstance(event.get("usage"), dict):
                self.usage = event["usage"]
            if self._capture and self._chars < self._max_chars:
                for choice in event.get("choices") or []:
                    delta = (choice or {}).get("delta") or {}
                    text = delta.get("content")
                    if isinstance(text, str):
                        self.parts.append(text)
                        self._chars += len(text)

    @property
    def text(self) -> Optional[str]:
        return "".join(self.parts)[: self._max_chars] if self.parts else None
