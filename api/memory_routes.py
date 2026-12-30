"""Memory routes (seat M4): what the FloBrain backend calls. See docs/memory/README.md.

Nothing is stored here, and nobody's permission is checked here: the backend does both. The
routes need the service key like every other route (``api/service_auth.py``).

Errors are ``{"detail", "code", "retryable"}`` and never repeat the request or a model answer.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from collections.abc import Coroutine, Sequence
from dataclasses import asdict
from functools import lru_cache
from typing import Annotated, Literal, TypeVar

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from openai import AsyncOpenAI
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError, model_validator
from starlette.requests import ClientDisconnect

from memory.capture.chat import CaptureResult, CaptureSwitch, capture_message, skip_reason
from memory.extraction.chunking import chunk_records
from memory.extraction.service import ExtractionService, failed_conversations
from memory.extraction.spaces import MAX_DESCRIPTION_LENGTH, Space, SpaceBook
from memory.extraction.types import (
    ExtractionNotAllowed,
    ExtractionPolicy,
    ExtractionRejected,
    NormalizedMessage,
    NormalizedRecord,
)
from memory.history.assemble import assemble, render
from memory.history.summary import SummaryNotAllowed, SummaryRejected, summarise_block
from memory.history.types import DocumentChunk, Summary, Turn
from memory.imports.filters import select
from memory.imports.pipeline import import_conversations
from memory.imports.sensitive import must_stay, screen
from memory.model import ModelMisconfigured, ModelUnavailable
from memory.openai_model import OpenAIJsonModel
from memory.ranking.rerank import RankItem, order
from memory.settings import MemorySettings
from services.openai_service import DEFAULT_MODEL, REASONING_EFFORT

router = APIRouter(prefix="/memory")
logger = logging.getLogger(__name__)

Id = Annotated[str, StringConstraints(min_length=1, max_length=255)]
Role = Literal["user", "assistant", "system", "tool", "unknown"]


# --- requests -------------------------------------------------------------------


class _Body(BaseModel):
    """Unknown fields and wrong types are refused: "false" must never count as a yes."""

    model_config = ConfigDict(extra="forbid", strict=True)


def _no_repeats(ids: Sequence[str]) -> None:
    if len(set(ids)) != len(ids):
        raise ValueError("repeated id")


class MessageIn(_Body):
    message_id: Id
    role: Role
    text: str

    def build(self) -> NormalizedMessage:
        return NormalizedMessage(self.message_id, self.role, self.text)


class RecordIn(_Body):
    record_id: Id
    provider: Literal["chatgpt", "claude", "gemini", "flobrain", "other"]
    messages: list[MessageIn]

    @model_validator(mode="after")
    def _check(self):
        _no_repeats([message.message_id for message in self.messages])
        return self

    def build(self) -> NormalizedRecord:
        return NormalizedRecord(self.record_id, self.provider, tuple(message.build() for message in self.messages))


class PolicyIn(_Body):
    allow_external_extraction: bool
    require_review: Literal[True] = True  # false can be allowed once the real model was measured
    default_sensitivity: Literal["normal", "sensitive", "private_only"] = "normal"
    allow_new_spaces: bool = True

    def build(self) -> ExtractionPolicy:
        return ExtractionPolicy(**self.model_dump())


class SpaceIn(_Body):
    key: str
    description: str = ""


class _WithSpaces(_Body):
    policy: PolicyIn
    # The user's approved spaces; None: the starter list. The list is part of every AI call, so it has a limit.
    spaces: Annotated[list[SpaceIn], Field(max_length=100)] | None = None

    @model_validator(mode="after")
    def _check_spaces(self):
        SpaceBook(self.build_spaces())  # refuses empty, too long and repeated names
        if any(must_stay(space.key, health_consent=True) for space in self.spaces or ()):
            raise ValueError("a space name holds a secret")  # it cannot be left out: the answer names spaces by it
        return self

    def build_spaces(self) -> list[Space] | None:
        """Every AI call contains the names and descriptions; a description with a secret is left out."""
        if self.spaces is None:
            return None
        spaces = []
        for space in self.spaces:
            # Exactly what would be sent. Name and description together: "wifi password" and "hunter2".
            text = " ".join(space.description.split())[:MAX_DESCRIPTION_LENGTH]
            secret = any(must_stay(sent, health_consent=True) for sent in (text, f"{space.key}: {text.lstrip(' :=-')}"))
            spaces.append(Space(space.key, "" if secret else text))
        return spaces


class ExtractIn(_WithSpaces):
    records: list[RecordIn]
    health_consent: bool = False

    @model_validator(mode="after")
    def _check(self):
        _no_repeats([record.record_id for record in self.records])
        return self


class ImportIn(ExtractIn):
    excluded: list[str] = []


class SwitchIn(_Body):
    enabled: bool
    paused: bool = False
    health_consent: bool = False


class CaptureIn(_WithSpaces):
    chat_id: Id
    message: MessageIn
    context: list[MessageIn] = []
    switch: SwitchIn


class RankItemIn(_Body):
    key: Id
    text: str
    may_leave: bool


class RankIn(_Body):
    question: str
    items: list[RankItemIn]

    @model_validator(mode="after")
    def _check(self):
        _no_repeats([item.key for item in self.items])
        return self


class TurnIn(_Body):
    turn_id: Id
    role: Role
    text: str
    files: Annotated[list[Id], Field(max_length=50)] = []

    def build(self) -> Turn:
        return Turn(self.turn_id, self.role, self.text, tuple(self.files))


class _WithTurns(_Body):
    turns: list[TurnIn]  # oldest first

    @model_validator(mode="after")
    def _check(self):
        _no_repeats([turn.turn_id for turn in self.turns])
        return self


class SummariseIn(_WithTurns):
    turns: Annotated[list[TurnIn], Field(min_length=1, max_length=200)]
    may_leave: bool


class SummaryIn(_Body):
    turn_ids: Annotated[list[Id], Field(min_length=1)]
    text: str


class DocumentIn(_Body):
    chunk_id: Id
    file_name: str
    text: str


class HistoryIn(_WithTurns):
    question: str
    ceiling: int
    chat_kind: Literal["brain", "room", "website"]
    question_files: Annotated[list[Id], Field(max_length=50)] = []
    summaries: list[SummaryIn] = []  # oldest first
    recalled: list[TurnIn] = []  # best match first
    documents: list[DocumentIn] = []  # best match first


# --- shared handling --------------------------------------------------------------


class _Refused(Exception):
    def __init__(self, status: int, code: str, detail: str, *, retryable: bool = False) -> None:
        super().__init__(code)
        self.response = JSONResponse({"detail": detail, "code": code, "retryable": retryable}, status)


Body = TypeVar("Body", bound=_Body)


def _whole_signs(data: bytes) -> bytes:
    """Half an emoji, as cut-off exports contain, becomes one question mark: positions stay the same."""
    if b"\\ud" not in data and b"\\uD" not in data:
        return data
    try:
        return json.dumps(json.loads(data), ensure_ascii=False).encode("utf-8", "replace")
    except (ValueError, RecursionError):
        return data  # refused by the check that follows


async def _read(request: Request, kind: type[Body], settings: MemorySettings) -> Body:
    """The checked body. Not FastAPI's own check: that one repeats the input in its answer."""
    limit = settings.max_request_kb * 1024
    data = bytearray()
    async for part in request.stream():
        data.extend(part)
        if len(data) > limit:
            raise _Refused(413, "too_large", "The request is too large.")
    try:
        return kind.model_validate_json(_whole_signs(bytes(data)))
    except ValidationError as exc:
        # Field names of ours only: an unknown name is the caller's text.
        fields = {str(error["loc"][0]) for error in exc.errors(include_input=False) if error["loc"]} & kind.model_fields.keys()
        where = f" Check: {', '.join(sorted(fields))}." if fields else ""
        raise _Refused(422, "invalid_request", f"The request is invalid.{where}") from None


@lru_cache(maxsize=1)
def _client() -> AsyncOpenAI:
    return AsyncOpenAI(max_retries=0)  # retries are counted by the memory package


def _model(settings: MemorySettings) -> OpenAIJsonModel:
    key = os.environ.get("OPENAI_API_KEY", "")
    if not key or key != key.strip() or not key.isascii():  # a stray line break would look like an outage
        raise ModelMisconfigured("OPENAI_API_KEY is missing or damaged")
    return OpenAIJsonModel(
        _client(), DEFAULT_MODEL, max_output_tokens=settings.max_output_tokens, reasoning_effort=REASONING_EFFORT
    )


async def _check_size(records: Sequence[NormalizedRecord], settings: MemorySettings) -> None:
    def too_many() -> bool:
        chunks = chunk_records(records, settings.max_chunk_tokens)
        return any(number > settings.max_request_chunks for number, _ in enumerate(chunks, 1))

    if await asyncio.to_thread(too_many):  # cutting a large text takes a moment; other requests go on
        raise _Refused(413, "too_large", "Too much text for one request. Send fewer conversations at a time.")


_CALLER_GONE = (499, "caller_gone", "The caller closed the connection.")
_NOT_CONFIGURED = (503, "not_configured", "The memory service has no working AI model.")
_UNAVAILABLE = (503, "model_unavailable", "The AI model is unavailable. Try again later.")
_INVALID = (502, "invalid_output", "The AI model gave no usable answer.")


async def _while_connected(request: Request, work: Coroutine) -> dict:
    """Stop paying for AI calls when the caller has gone."""
    task = asyncio.ensure_future(work)
    try:
        while not (await asyncio.wait({task}, timeout=2))[0]:
            if await request.is_disconnected():
                raise _Refused(*_CALLER_GONE)
        return task.result()
    finally:
        task.cancel()
        await asyncio.wait({task})  # so that nothing is still running when we answer


def _route(path: str, kind: type[Body]):
    """Register ``handler(body, settings)`` and turn every known failure into an error answer."""

    def register(handler):
        async def endpoint(request: Request) -> JSONResponse:
            try:
                settings = MemorySettings.from_env()
            except ValueError as exc:  # names the setting, never its value
                logger.error("A MEMORY_ setting is invalid: %s", exc)
                return _Refused(*_NOT_CONFIGURED).response
            try:
                return JSONResponse(await _while_connected(request, handler(await _read(request, kind, settings), settings)))
            except _Refused as refused:
                return refused.response
            except ClientDisconnect:
                return _Refused(*_CALLER_GONE).response
            except (ExtractionNotAllowed, SummaryNotAllowed):
                return _Refused(403, "not_allowed", "This text may not be sent to an AI model.").response
            except ModelMisconfigured as exc:
                logger.error("The memory model cannot be used: %s", exc)
                return _Refused(*_NOT_CONFIGURED).response
            except ModelUnavailable:
                return _Refused(*_UNAVAILABLE, retryable=True).response
            except (ExtractionRejected, SummaryRejected):
                return _Refused(*_INVALID).response

        endpoint.__name__, endpoint.__doc__ = handler.__name__, handler.__doc__
        router.post(path)(endpoint)
        return handler

    return register


# --- routes -----------------------------------------------------------------------


@_route("/extract", ExtractIn)
async def extract(body: ExtractIn, settings: MemorySettings) -> dict:
    """Pasted text or notes to memory candidates. Secrets and health details are held back first."""
    records = [record.build() for record in body.records]
    await _check_size(records, settings)
    screened = await asyncio.to_thread(screen, records, health_consent=body.health_consent, need_user=False)
    model = _model(settings)
    outcome = await ExtractionService(model, settings).extract(screened.records, body.policy.build(), body.build_spaces())
    return {
        **asdict(outcome), "failed": _failed(outcome.failed), "withheld_by_category": screened.withheld_by_category,
        "total_tokens": model.total_tokens,
    }


def _failed(conversations: dict[str, str]) -> list[dict]:
    return [
        {"conversation_id": key, "error": error, "retryable": error == "unavailable"} for key, error in conversations.items()
    ]


@_route("/import", ImportIn)
async def import_records(body: ImportIn, settings: MemorySettings) -> dict:
    """Exported conversations to candidates. Secrets and health details are held back first."""
    records = [record.build() for record in body.records]
    await _check_size((await asyncio.to_thread(select, records, body.excluded)).records, settings)  # only what is sent counts
    model = _model(settings)
    *pieces, summary = [
        item
        async for item in import_conversations(
            records, body.policy.build(), ExtractionService(model, settings),
            excluded=body.excluded, health_consent=body.health_consent, spaces=body.build_spaces(),
        )
    ]
    if summary.failure:
        raise _Refused(*_UNAVAILABLE, retryable=True) if summary.failure == "unavailable" else _Refused(*_INVALID)
    return {
        "drafts": [asdict(draft) for piece in pieces for draft in piece.outcome.drafts],
        "failed": _failed(failed_conversations(piece.outcome for piece in pieces)),
        "summary": asdict(summary),
        "total_tokens": model.total_tokens,
    }


@_route("/capture", CaptureIn)
async def capture(body: CaptureIn, settings: MemorySettings) -> dict:
    """One new chat message to candidates, if the user switched capture on."""
    message, context = body.message.build(), [item.build() for item in body.context]
    switch = CaptureSwitch(body.switch.enabled, body.switch.paused, body.switch.health_consent)
    skipped = await asyncio.to_thread(skip_reason, message, switch, settings)
    if skipped:  # before anything that needs a model or a limit
        return {**asdict(CaptureResult(body.chat_id, message.message_id, skipped=skipped)), "total_tokens": 0}
    await _check_size([NormalizedRecord(body.chat_id, "flobrain", (message,))], settings)
    model = _model(settings)
    result = await capture_message(
        body.chat_id, message, context, switch, body.policy.build(),
        ExtractionService(model, settings), body.build_spaces(), settings,
    )
    return {**asdict(result), "total_tokens": model.total_tokens}


@_route("/rank", RankIn)
async def rank(body: RankIn, settings: MemorySettings) -> dict:
    """Search results, best first. When the model fails they keep their order: see ``fallback``."""
    items = [RankItem(item.key, item.text, item.may_leave) for item in body.items]
    try:
        model = _model(settings)
    except ModelMisconfigured:
        return {"keys": [item.key for item in items], "scores": {}, "fallback": "not_configured", "total_tokens": 0}
    result = await order(body.question, items, model, settings)
    return {
        "keys": [item.key for item in result.items],
        "scores": result.scores,
        "fallback": result.fallback,
        "total_tokens": model.total_tokens,
    }


@_route("/summarise", SummariseIn)
async def summarise(body: SummariseIn, settings: MemorySettings) -> dict:
    """One summary of a block of older turns."""
    model = _model(settings)
    turns = [turn.build() for turn in body.turns]
    summary = await summarise_block(turns, model, may_leave=body.may_leave, settings=settings)
    return {"turn_ids": summary.turn_ids, "text": summary.text, "cut_turn_ids": summary.cut_turn_ids, "total_tokens": model.total_tokens}


class _SentHistory:
    """The history the backend sent with the request, read like a store."""

    def __init__(self, body: HistoryIn) -> None:
        self._newest_first = [turn.build() for turn in reversed(body.turns)]
        self._body = body

    async def turns_before(self, turn_id: str | None, limit: int) -> list[Turn]:
        ids = [turn.turn_id for turn in self._newest_first]
        start = ids.index(turn_id) + 1 if turn_id in ids else 0
        return self._newest_first[start : start + limit]

    async def summaries_before(self, turn_id: str | None, limit: int) -> list[Summary]:
        return [Summary(tuple(item.turn_ids), item.text) for item in reversed(self._body.summaries)][:limit]

    async def search_turns(self, question: str, before_turn_id: str | None, limit: int) -> list[Turn]:
        return [turn.build() for turn in self._body.recalled[:limit]]

    async def search_documents(self, question: str, limit: int) -> list[DocumentChunk]:
        return [DocumentChunk(item.chunk_id, item.file_name, item.text) for item in self._body.documents[:limit]]


@_route("/history", HistoryIn)
async def history(body: HistoryIn, settings: MemorySettings) -> dict:
    """The part of a chat to send with a question, within ``ceiling`` tokens. No AI call."""
    bundle = await assemble(
        # The searches are already done, so a question without text (only a photo) changes nothing here.
        _SentHistory(body), body.question if body.question.strip() else "?", before_turn_id=None, ceiling=body.ceiling, needs_history=bool(body.recalled),
        chat_kind=body.chat_kind, question_files=body.question_files, settings=settings,
    )
    return {
        "messages": render(bundle),
        "recent_turn_ids": [turn.turn_id for turn in bundle.recent],
        "tokens": bundle.tokens,
        "left_out": {
            **bundle.left_out,
            "recalled": bundle.left_out["recalled"] + max(0, len(body.recalled) - settings.history_recall_limit),
            "documents": bundle.left_out["documents"] + max(0, len(body.documents) - settings.history_recall_limit),
            "summaries": bundle.left_out["summaries"] + max(0, len(body.summaries) - settings.history_page_size),
        },
    }
