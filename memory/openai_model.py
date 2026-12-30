"""The real model behind ``JsonModel``: OpenAI Chat Completions with a strict JSON schema."""

from __future__ import annotations

import json
import logging

from openai import (
    APIStatusError,
    AsyncOpenAI,
    AuthenticationError,
    BadRequestError,
    NotFoundError,
    OpenAIError,
    PermissionDeniedError,
    UnprocessableEntityError,
)

from memory.model import ModelMisconfigured, ModelRefused, ModelUnavailable

logger = logging.getLogger(__name__)

# A 400 about one of these is about our settings, not about the text: no request will work.
_SETTING_CODES = frozenset({"unsupported_parameter", "unsupported_value", "model_not_found"})
_SETTINGS = frozenset({"model", "temperature", "reasoning_effort", "max_completion_tokens", "response_format", "store"})


class OpenAIJsonModel:
    """Make one per request: ``total_tokens`` then holds what the request cost.

    No cache, no retry and no other model. Errors never contain the prompt, the answer or the
    provider's message.
    """

    def __init__(self, client: AsyncOpenAI, model: str, *, max_output_tokens: int, reasoning_effort: str = "") -> None:
        self._client = client
        self._model = model
        self._options = {"max_completion_tokens": max_output_tokens, "temperature": 0, "store": False}
        if reasoning_effort:  # left out for models that do not accept it
            self._options["reasoning_effort"] = reasoning_effort
        self.total_tokens = 0

    async def complete_json(self, *, system: str, user: str, schema: dict, timeout_s: float) -> dict:
        try:
            response = await self._client.chat.completions.create(
                model=self._model,
                messages=[{"role": "system", "content": _sendable(system)}, {"role": "user", "content": _sendable(user)}],
                response_format={"type": "json_schema", "json_schema": {"name": "answer", "strict": True, "schema": schema}},
                timeout=timeout_s,
                **self._options,
            )
        except (BadRequestError, UnprocessableEntityError) as exc:
            if exc.code in _SETTING_CODES or exc.param in _SETTINGS:
                raise ModelMisconfigured(type(exc).__name__) from None
            raise ModelRefused("the model refused the request") from None
        except (AuthenticationError, PermissionDeniedError, NotFoundError) as exc:
            raise ModelMisconfigured(type(exc).__name__) from None
        except (OpenAIError, ValueError) as exc:  # ValueError: the body of the response itself was broken
            raise ModelUnavailable(type(exc).__name__, retry_after=_retry_after(exc)) from None
        used = response.usage.total_tokens if response.usage else 0
        self.total_tokens += used
        logger.info("Memory model call: %s, %d tokens", self._model, used)

        choice = response.choices[0] if response.choices else None
        # "length" is an answer that was cut off: it must fail, even if it happens to be valid JSON.
        if choice is None or choice.finish_reason != "stop" or not choice.message.content:
            raise ValueError("the answer is incomplete")
        try:
            answer = json.loads(choice.message.content)
            json.dumps(answer, ensure_ascii=False).encode("utf-8")  # half an emoji could not be sent back or stored
            return answer
        except (ValueError, RecursionError):
            raise ValueError("the answer is not JSON") from None


def _retry_after(exc: Exception) -> float | None:
    try:
        return max(0.0, float(exc.response.headers["retry-after"])) if isinstance(exc, APIStatusError) else None
    except (KeyError, ValueError):
        return None


def _sendable(text: str) -> str:
    """Half of an emoji cannot be sent; it becomes a question mark of the same length."""
    return text.encode("utf-8", "replace").decode("utf-8")
