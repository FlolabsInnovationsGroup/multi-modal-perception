"""Opt-in MiniCPM-V 4.6 bridge through FloRouter, not through customer BYOK.

Only the approved FloRouter URL and app key from the service environment are used.
The upstream model and fallback policy cannot be changed by the caller. No model
weights, direct vLLM connection or customer credentials are required here.
"""

from __future__ import annotations

import base64
import binascii
import json
import re
from dataclasses import dataclass, field
from typing import Mapping, Optional
from urllib.parse import urlsplit

import httpx

MODEL_ALIAS = "minicpm-v-4.6"
STOP_TOKEN_IDS = (248044, 248046)
MAX_TEXT_LENGTH = 16_384
MAX_IMAGE_BYTES = 4 * 1024 * 1024
MAX_RESPONSE_BYTES = 1024 * 1024
MAX_REQUEST_BYTES = 6 * 1024 * 1024
MAX_TOKENS = 1024
_IMAGE_PATTERN = re.compile(r"\Adata:image/(png|jpeg|webp);base64,([A-Za-z0-9+/]*={0,2})\Z")
# An inference server may report its checkpoint rather than LiteLLM's alias.
_ALLOWED_MODEL_NAMES = frozenset({
    MODEL_ALIAS,
    "openbmb/MiniCPM-V-4.6",
    "openai/openbmb/MiniCPM-V-4.6",
})


class MiniCPMError(Exception):
    """Safe, content-free error to return across the multimodal boundary."""

    def __init__(self, code: str, status: int = 502) -> None:
        self.code = code
        self.status = status
        super().__init__(code)


@dataclass(frozen=True)
class MiniCPMSettings:
    base_url: str
    app_key: str = field(repr=False)
    app_name: str = "multimodal"

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> "MiniCPMSettings":
        url = (env.get("FLOROUTER_BASE_URL") or "").strip().rstrip("/")
        app_key = env.get("FLOROUTER_APP_KEY") or ""
        app_name = env.get("FLOROUTER_APP_NAME") or "multimodal"
        parsed = urlsplit(url)
        if (parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username
                or parsed.password or parsed.query or parsed.fragment or parsed.path):
            raise MiniCPMError("minicpm_not_configured", 503)
        # Do not transmit the FloRouter app key over the public Internet in plaintext.
        host = parsed.hostname or ""
        local_http = (host in {"localhost", "127.0.0.1", "::1", "florouter"}
                      or host.endswith((".internal", ".svc", ".cluster.local")))
        if parsed.scheme == "http" and not local_http:
            raise MiniCPMError("minicpm_not_configured", 503)
        if (len(app_key) < 32 or not app_key.isascii() or app_key != app_key.strip()
                or not app_name or not app_name.isascii() or not app_name.isidentifier()):
            raise MiniCPMError("minicpm_not_configured", 503)
        return cls(base_url=url, app_key=app_key, app_name=app_name)


def validate_image_data_url(value: str) -> str:
    """Allow small embedded images only; never have vLLM fetch caller-supplied URLs."""
    if not isinstance(value, str) or len(value) > (MAX_IMAGE_BYTES * 4 // 3 + 100):
        raise MiniCPMError("invalid_image", 422)
    match = _IMAGE_PATTERN.fullmatch(value)
    if match is None:
        raise MiniCPMError("invalid_image", 422)
    mime, encoded = match.groups()
    try:
        decoded = base64.b64decode(encoded, validate=True)
    except (ValueError, binascii.Error):
        raise MiniCPMError("invalid_image", 422) from None
    if not decoded or len(decoded) > MAX_IMAGE_BYTES:
        raise MiniCPMError("invalid_image", 422)
    if not (
        (mime == "png" and decoded.startswith(b"\x89PNG\r\n\x1a\n"))
        or (mime == "jpeg" and decoded.startswith(b"\xff\xd8\xff"))
        or (mime == "webp" and decoded.startswith(b"RIFF") and decoded[8:12] == b"WEBP")
    ):
        raise MiniCPMError("invalid_image", 422)
    return value


class MiniCPMClient:
    """One-request client, isolated from the customer-key /provider/invoke path."""

    def __init__(self, settings: MiniCPMSettings, *, transport: Optional[httpx.AsyncBaseTransport] = None) -> None:
        self.settings = settings
        self.transport = transport

    async def generate(
        self,
        *,
        text: str,
        image_data_url: Optional[str] = None,
        private: bool = False,
        max_tokens: int = 256,
    ) -> tuple[str, str]:
        if not isinstance(text, str) or not text.strip() or len(text) > MAX_TEXT_LENGTH:
            raise MiniCPMError("invalid_text", 422)
        if type(private) is not bool or type(max_tokens) is not int or not 1 <= max_tokens <= MAX_TOKENS:
            raise MiniCPMError("invalid_options", 422)
        content: str | list[dict]
        if image_data_url is None:
            content = text
        else:
            image = validate_image_data_url(image_data_url)
            content = [
                {"type": "text", "text": text},
                {"type": "image_url", "image_url": {"url": image}},
            ]
        payload = {
            "model": MODEL_ALIAS,  # explicit, no fallback: never change models behind the user's back
            "messages": [{"role": "user", "content": content}],
            "metadata": {"app": self.settings.app_name, "private": private},
            "max_tokens": max_tokens,
            "stop_token_ids": list(STOP_TOKEN_IDS),
            "stream": False,
        }
        try:
            async with httpx.AsyncClient(
                transport=self.transport, timeout=httpx.Timeout(45.0, connect=5.0),
                follow_redirects=False, trust_env=False,
            ) as client:
                async with client.stream(
                    "POST", self.settings.base_url + "/v1/chat/completions",
                    headers={"authorization": f"Bearer {self.settings.app_key}"}, json=payload,
                ) as response:
                    if response.is_redirect:
                        raise MiniCPMError("minicpm_upstream_rejected")
                    if response.status_code != 200:
                        # Do not relay upstream bodies, which might reflect input or credentials.
                        raise MiniCPMError("minicpm_upstream_rejected", 502)
                    # In a misconfigured LiteLLM fallback, fail rather than relabel another model.
                    served = response.headers.get("x-florouter-model")
                    cause = response.headers.get("x-florouter-cause")
                    if cause != "explicit" or served not in _ALLOWED_MODEL_NAMES:
                        raise MiniCPMError("minicpm_model_mismatch")
                    body = bytearray()
                    async for chunk in response.aiter_bytes():
                        body.extend(chunk)
                        if len(body) > MAX_RESPONSE_BYTES:
                            raise MiniCPMError("minicpm_invalid_response")
        except httpx.TimeoutException:
            raise MiniCPMError("minicpm_timeout", 504) from None
        except httpx.HTTPError:
            raise MiniCPMError("minicpm_unavailable", 503) from None
        try:
            parsed = json.loads(body)
            result = parsed["choices"][0]["message"]["content"]
            if not isinstance(result, str) or not result.strip():
                raise ValueError("empty completion")
        except (ValueError, KeyError, IndexError, TypeError, AttributeError):
            raise MiniCPMError("minicpm_invalid_response") from None
        return result, "image" if image_data_url is not None else "text"
