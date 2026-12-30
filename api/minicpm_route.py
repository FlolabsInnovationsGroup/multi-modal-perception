"""Optional MiniCPM bridge using the existing MULTIMODAL_API_KEY middleware.

POST /minicpm/invoke accepts bounded JSON: {text, image_data_url?, private?, max_tokens?}.
The image must be an embedded data URL, not an external image URL. This endpoint
uses a FloRouter application key, NOT a customer's provider credential. main.py
adds it only when MINICPM_ENABLED is "true". The reply has the fields of /process.
"""

from __future__ import annotations

import json
import os

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from schemas import PerceptionReply
from services.minicpm_florouter import (
    MAX_REQUEST_BYTES,
    MAX_TEXT_LENGTH,
    MAX_TOKENS,
    MODEL_ALIAS,
    MiniCPMClient,
    MiniCPMError,
    MiniCPMLimits,
    MiniCPMSettings,
)

router = APIRouter()
limits = MiniCPMLimits()


class MiniCPMInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    text: str = Field(min_length=1, max_length=MAX_TEXT_LENGTH)
    image_data_url: str | None = None
    private: bool = False
    max_tokens: int = Field(default=256, ge=1, le=MAX_TOKENS)


def _error(exc: MiniCPMError) -> JSONResponse:
    return JSONResponse(status_code=exc.status, content={"error_code": exc.code})


@router.post("/minicpm/invoke")
async def invoke_minicpm(request: Request):
    """Forward one explicit model request. This route does not change /process."""
    try:
        with limits.slot(os.environ):        # before the body is read: a refused upload costs nothing
            return await _answer(request)
    except MiniCPMError as exc:
        return _error(exc)


async def _answer(request: Request) -> PerceptionReply:
    chunks = bytearray()
    async for part in request.stream():
        chunks.extend(part)
        if len(chunks) > MAX_REQUEST_BYTES:
            raise MiniCPMError("request_too_large", 413)
    try:
        body = json.loads(chunks)
        args = MiniCPMInput.model_validate(body)
    except (ValueError, TypeError, RecursionError, ValidationError):
        # RecursionError: very deeply nested JSON must be a 422, not a 500.
        raise MiniCPMError("invalid_request", 422) from None
    settings = MiniCPMSettings.from_env(os.environ)
    answer = await MiniCPMClient(settings).generate(
        text=args.text, image_data_url=args.image_data_url,
        private=args.private, max_tokens=args.max_tokens,
    )
    return PerceptionReply(result=answer.text, model=MODEL_ALIAS, file_type=answer.file_type,
                           total_tokens=answer.total_tokens, prompt_tokens=answer.prompt_tokens,
                           completion_tokens=answer.completion_tokens)
