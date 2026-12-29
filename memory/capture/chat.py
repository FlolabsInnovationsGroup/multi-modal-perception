"""One new chat message in, memory candidates for review out.

Capture is off unless the user switched it on. When a message may not be captured, nothing is
sent to a model and nothing is produced.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, replace

from memory.extraction.chunking import ROLES, Segment, render_segment
from memory.extraction.service import UNAVAILABLE, ExtractionService
from memory.extraction.spaces import Space
from memory.extraction.types import CandidateDraft, ExtractionPolicy, NormalizedMessage, NormalizedRecord
from memory.imports.sensitive import HEALTH, must_stay
from memory.settings import MemorySettings
from memory.tokens import count_tokens, fitting_end

IMPORT_METHOD = "native_capture"
PROVIDER = "flobrain"

CAPTURE_OFF = "capture_off"
CHAT_PAUSED = "chat_paused"
NOT_THE_USER = "not_the_user"
TOO_SHORT = "too_short"
SECRET = "secret"
HEALTH_WITHOUT_CONSENT = "health_without_consent"


@dataclass(frozen=True)
class CaptureSwitch:
    enabled: bool = False  # the user's own switch
    paused: bool = False  # this chat only
    health_consent: bool = False  # the user agreed that health details go to the AI model


@dataclass(frozen=True)
class CaptureResult:
    chat_id: str
    message_id: str
    skipped: str | None = None  # None, or why the message was not captured
    candidates: tuple[CandidateDraft, ...] = ()
    new_spaces: tuple[str, ...] = ()  # only those a kept candidate uses
    context_only: int = 0  # dropped: supported by earlier messages alone
    rejected_candidates: int = 0  # dropped by extraction, for example a made-up quote
    chunks_total: int = 0
    chunks_failed: int = 0  # above 0: part of a long message was not read
    retryable: bool = False  # a part was not read because the model was unavailable
    import_method: str = IMPORT_METHOD


def skip_reason(
    message: NormalizedMessage, switch: CaptureSwitch, settings: MemorySettings | None = None
) -> str | None:
    """None when the message may be captured, else a reason code. Anything but a clear yes is off."""
    settings = settings or MemorySettings.from_env()
    if switch.enabled is not True:
        return CAPTURE_OFF
    if switch.paused is not False:
        return CHAT_PAUSED
    if message.role != "user":
        return NOT_THE_USER
    # In bytes: a sentence in Chinese or Korean says as much with far fewer characters.
    if len(message.text.strip().encode("utf-8", "replace")) < settings.capture_min_chars:
        return TOO_SHORT
    found = must_stay(message.text, health_consent=switch.health_consent is True)
    if found:
        return HEALTH_WITHOUT_CONSENT if found == [HEALTH] else SECRET
    return None


def _fit_context(
    message: NormalizedMessage, earlier: Sequence[NormalizedMessage], max_tokens: int
) -> tuple[list[NormalizedMessage], dict[str, int]]:
    """The newest context that shares one chunk with the message, and what was cut off each start.

    Context has to be in the same model call to help, and a call for context alone would be paid
    for nothing. A message that is too long keeps its end, where a question or proposal stands.
    """
    def frame(role: str) -> int:
        return count_tokens(render_segment(Segment("m999", "", role if role in ROLES else "unknown", "", 0)))

    room = max_tokens - frame(message.role) - count_tokens(message.text)
    kept, cut_off = [], {}
    for item in reversed(earlier):
        room -= frame(item.role)
        if room < 1:
            break
        start = len(item.text) - fitting_end(item.text[::-1], 0, room) if item.text else 0
        text = item.text[start:]
        room -= count_tokens(text)
        if room < 0:
            break
        kept.append(replace(item, text=text))
        cut_off[item.message_id] = start
        if start:
            break
    return kept[::-1], cut_off


def _in_original_positions(draft: CandidateDraft, cut_off: dict[str, int]) -> CandidateDraft:
    return replace(draft, evidence=tuple(
        replace(item, span_start=item.span_start + shift, span_end=item.span_end + shift)
        for item in draft.evidence
        for shift in (cut_off.get(item.message_id, 0),)
    ))


async def capture_message(
    chat_id: str,
    message: NormalizedMessage,
    context: Sequence[NormalizedMessage],
    switch: CaptureSwitch,
    policy: ExtractionPolicy,
    service: ExtractionService,
    spaces: Iterable[Space] | None = None,
    settings: MemorySettings | None = None,
) -> CaptureResult:
    """Candidates that the new message supports. Every one of them waits for the user's review.

    ``context`` holds earlier messages of this chat, oldest first. It only helps to understand the
    new one: a candidate without evidence in the new message is dropped and counted. The policy
    covers the context too, so leave out of it whatever may not go to the model.

    Raises ``ExtractionUnavailable`` (try again later), ``ExtractionRejected`` (trying again will
    not help) or ``ExtractionNotAllowed`` (nothing was sent).
    """
    settings = settings or MemorySettings.from_env()
    reason = await asyncio.to_thread(skip_reason, message, switch, settings)  # a long message takes a moment
    if reason:
        return CaptureResult(chat_id, message.message_id, skipped=reason)

    max_tokens = policy.max_chunk_tokens or settings.max_chunk_tokens
    # A repeated id counts once, as its newest version: evidence names a message by its id alone.
    earlier = {item.message_id: item for item in context if item.message_id != message.message_id}
    consent = switch.health_consent is True
    newest = [*earlier.values()][-settings.capture_context_messages :]
    # Before anything is cut: "my password is" can be cut off and leave the password.
    recent = await asyncio.to_thread(
        lambda: [item for item in newest if not must_stay(item.text, health_consent=consent)]
    )
    kept, cut_off = _fit_context(message, recent, max_tokens)
    outcome = await service.extract(
        [NormalizedRecord(chat_id, PROVIDER, (*kept, message))],
        replace(policy, require_review=True, max_chunk_tokens=max_tokens),
        spaces,
    )
    candidates = tuple(
        _in_original_positions(draft, cut_off)
        for draft in outcome.drafts
        if any(item.message_id == message.message_id for item in draft.evidence)
    )
    return CaptureResult(
        chat_id,
        message.message_id,
        candidates=candidates,
        new_spaces=tuple(dict.fromkeys(draft.space for draft in candidates if draft.space_is_new)),
        context_only=len(outcome.drafts) - len(candidates),
        rejected_candidates=outcome.rejected_candidates,
        chunks_total=outcome.chunks_total,
        chunks_failed=outcome.chunks_failed,
        retryable=UNAVAILABLE in outcome.failed.values(),
    )
