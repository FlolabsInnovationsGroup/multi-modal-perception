"""Reject malformed chat requests before routing.

A request that no model can answer is refused here with an OpenAI-style 400
that says what is wrong, before the classifier or any model is called. Without
this, a bad body is labelled, routed and paid for, and the error that finally
comes back is LiteLLM's, sometimes as a 500 after every fallback has failed the
same way.

The checks are about the shape of the request only. They never look at what
the text says.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Optional

from .config import RequestsCfg

ROLES = {"system", "developer", "user", "assistant", "tool", "function"}
TOKEN_LIMIT_FIELDS = ("max_tokens", "max_completion_tokens")


@dataclass(frozen=True)
class RequestProblem:
    code: str
    message: str
    param: Optional[str] = None


def _part_problem(part: Any, where: str, allowed: list[str]) -> tuple[Optional[RequestProblem], bool]:
    """Check one content part. Returns (problem, has_content)."""
    if not isinstance(part, dict):
        return RequestProblem("invalid_content", f"{where} must be an object with a 'type'.", where), False
    kind = part.get("type")
    if not isinstance(kind, str) or kind not in allowed:
        return RequestProblem(
            "unsupported_content_part",
            f"{where} has type {kind!r}, which Chat Completions does not accept. "
            f"Use one of: {', '.join(allowed)}.",
            where,
        ), False
    if kind == "text":
        text = part.get("text")
        if not isinstance(text, str):
            return RequestProblem("invalid_content", f"{where} is a text part without a 'text' string.", where), False
        return None, bool(text.strip())
    if kind == "image_url":
        image = part.get("image_url")
        url = image.get("url") if isinstance(image, dict) else image
        if not isinstance(url, str) or not url:
            return RequestProblem("invalid_content", f"{where} is an image_url part without a 'url'.", where), False
        return None, True
    # Any other accepted type (audio, file, refusal) carries content of its own.
    return None, True


def metadata_problem(body: dict) -> Optional[RequestProblem]:
    """`metadata`, when sent, must be an object.

    Checked even when request checks are off: a `metadata` that is silently
    ignored would drop `private` and fail open.
    """
    metadata = body.get("metadata")
    if metadata is not None and not isinstance(metadata, dict):
        return RequestProblem("invalid_metadata", "'metadata' must be a JSON object.", "metadata")
    return None


def check_suggest_request(body: dict, cfg: RequestsCfg) -> Optional[RequestProblem]:
    """The checks for /v1/route/suggest, where `messages` is optional."""
    problem = metadata_problem(body)
    if problem or "messages" not in body:
        return problem
    return check_request(body, cfg)


def check_request(body: dict, cfg: RequestsCfg) -> Optional[RequestProblem]:
    """The first thing wrong with the request, or None."""
    problem = metadata_problem(body)
    if problem or not cfg.check:
        return problem

    for name in TOKEN_LIMIT_FIELDS:
        value = body.get(name)
        if value is None:
            continue
        if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            return RequestProblem("invalid_max_tokens", f"'{name}' must be a positive integer.", name)

    messages = body.get("messages")
    if messages is None:
        return RequestProblem("missing_messages", "'messages' is required: a list of chat messages.", "messages")
    if not isinstance(messages, list):
        return RequestProblem("invalid_messages", "'messages' must be a list of chat messages.", "messages")
    if not messages:
        return RequestProblem("invalid_messages", "'messages' must not be empty.", "messages")

    has_content = False
    for i, message in enumerate(messages):
        where = f"messages[{i}]"
        if not isinstance(message, dict):
            return RequestProblem("invalid_messages", f"{where} must be an object.", where)
        role = message.get("role")
        if not isinstance(role, str) or role not in ROLES:
            return RequestProblem(
                "invalid_role", f"{where} needs a 'role', one of: {', '.join(sorted(ROLES))}.", f"{where}.role"
            )
        content = message.get("content")
        if content is None:
            continue  # allowed, e.g. an assistant turn that only calls tools
        if isinstance(content, str):
            has_content = has_content or bool(content.strip())
            continue
        if not isinstance(content, list):
            return RequestProblem("invalid_content", f"{where}.content must be a string or a list of parts.", f"{where}.content")
        for j, part in enumerate(content):
            problem, filled = _part_problem(part, f"{where}.content[{j}]", cfg.content_part_types)
            if problem:
                return problem
            has_content = has_content or filled

    if not has_content:
        return RequestProblem("empty_messages", "No message has any text or other content to answer.", "messages")
    return None
