"""Read the routing fields and the facts hard rules need from a chat request."""
from __future__ import annotations

import json
import math
import re
import unicodedata
from collections import Counter
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Any, Optional

from .config import AUTO, TokensCfg

IMAGE_PART_TYPES = {"image_url", "input_image", "image"}
FILE_PART_TYPES = {"file", "input_file"}
AUDIO_PART_TYPES = {"input_audio", "audio"}
# Request fields through which LiteLLM can send a request on to another model.
# Hard rules marked always_enforced must hold for every model named in them.
MODEL_LIST_FIELDS = ("fallbacks", "context_window_fallbacks", "content_policy_fallbacks")
# The only values of metadata.private that mean "not private". Anything else,
# including values nobody anticipated, means private: the flag fails closed.
NOT_PRIVATE = {"", "false", "0", "no", "off", "n"}


@dataclass(frozen=True)
class RequestFeatures:
    model: str
    app: Optional[str]
    conversation_id: Optional[str]
    task_type: Optional[str]
    difficulty: Optional[str]
    private: bool
    has_image: bool
    est_input_tokens: int
    max_output_tokens: int
    stream: bool
    # Model lists the client sent in MODEL_LIST_FIELDS, as sent.
    client_model_lists: dict[str, Any] = field(default_factory=dict)
    # metadata.mode, trimmed and lower-cased: the routing mode the request asks for.
    mode: Optional[str] = None


def _as_str(value: Any) -> Optional[str]:
    if isinstance(value, str) and value.strip():
        return value.strip()
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return str(value)
    return None


def _as_label(value: Any) -> Optional[str]:
    """A task type or difficulty from the app, trimmed and lower-cased."""
    text = _as_str(value)
    return text.lower() if text is not None else None


def is_private(value: Any) -> bool:
    """metadata.private. Only an explicit false value means not private (NFR-8)."""
    if value is None or value is False:
        return False
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return value != 0
    if isinstance(value, str):
        return value.strip().lower() not in NOT_PRIVATE
    return True


def _part_type(part: dict) -> Optional[str]:
    """A content part's type, or None when it is not a string (so set lookups never raise)."""
    kind = part.get("type")
    return kind if isinstance(kind, str) else None


def attachment_counts(content: Any) -> tuple[int, int]:
    """Return (file_parts, audio_parts) in a message's content: content with no text to estimate."""
    if not isinstance(content, list):
        return 0, 0
    kinds = [_part_type(part) for part in content if isinstance(part, dict)]
    return sum(k in FILE_PART_TYPES for k in kinds), sum(k in AUDIO_PART_TYPES for k in kinds)


def part_text(content: Any) -> tuple[str, int]:
    """Return (text, image_count) for a message's content."""
    if isinstance(content, str):
        return content, 0
    if not isinstance(content, list):
        return "", 0
    texts: list[str] = []
    images = 0
    for part in content:
        if isinstance(part, str):
            texts.append(part)
        elif isinstance(part, dict):
            if _part_type(part) in IMAGE_PART_TYPES:
                images += 1
            elif isinstance(part.get("text"), str):
                texts.append(part["text"])
    return "\n".join(texts), images


# --- token estimate ----------------------------------------------------------
#
# One estimator for every script, used by the context-window rule and for the
# classifier's input cut. Characters fall into four classes, each with its own
# characters-per-token ratio in policy.tokens. Tokenisers trained mostly on
# English spend about one token per CJK character, about one per two characters
# of other non-Latin scripts, and often one per digit.

REST, DIGIT, NON_LATIN, DENSE = "rest", "digit", "non_latin", "dense"

_DENSE_RANGES = (
    (0x1100, 0x11FF),    # Hangul Jamo
    (0x2E80, 0x9FFF),    # CJK radicals, punctuation, kana, Bopomofo, CJK ideographs
    (0xA960, 0xA97F),    # Hangul Jamo Extended-A
    (0xAC00, 0xD7FF),    # Hangul syllables and Jamo Extended-B
    (0xF900, 0xFAFF),    # CJK compatibility ideographs
    (0xFE30, 0xFE4F),    # CJK compatibility forms
    (0xFF00, 0xFFEF),    # half- and full-width forms
    (0x1F000, 0x1FAFF),  # emoji and pictographs
    (0x20000, 0x3FFFF),  # CJK extensions B onwards
)
_LATIN_RANGES = (
    (0x0080, 0x024F),  # Latin-1 Supplement, Latin Extended-A and -B
    (0x1E00, 0x1EFF),  # Latin Extended Additional
    (0x2C60, 0x2C7F),  # Latin Extended-C
    (0xA720, 0xA7FF),  # Latin Extended-D
)


def _in(ranges: tuple[tuple[int, int], ...], code: int) -> bool:
    return any(low <= code <= high for low, high in ranges)


@lru_cache(maxsize=65536)
def char_class(ch: str) -> str:
    """Which estimate class a character belongs to."""
    code = ord(ch)
    if code < 128:
        return DIGIT if "0" <= ch <= "9" else REST
    if _in(_DENSE_RANGES, code):
        return DENSE
    category = unicodedata.category(ch)
    if category[0] in "LM":  # letters and the marks that combine with them
        return REST if _in(_LATIN_RANGES, code) else NON_LATIN
    if category == "Nd":
        return DIGIT
    if category[0] == "Z":
        return REST
    return DENSE  # symbols, emoji parts and punctuation outside ASCII


def _ratios(tokens: TokensCfg) -> dict[str, float]:
    return {
        REST: tokens.chars_per_token,
        DIGIT: tokens.digit_chars_per_token,
        NON_LATIN: tokens.non_latin_chars_per_token,
        DENSE: tokens.cjk_chars_per_token,
    }


def _token_cost(text: str, tokens: TokensCfg) -> float:
    if not text:
        return 0.0
    ratios = _ratios(tokens)
    if text.isascii():  # fast path: only digits and the rest
        digits = sum(text.count(d) for d in "0123456789")
        return digits / ratios[DIGIT] + (len(text) - digits) / ratios[REST]
    per_class: dict[str, int] = {}
    for ch, count in Counter(text).items():  # counts distinct characters, so long text stays cheap
        kind = char_class(ch)
        per_class[kind] = per_class.get(kind, 0) + count
    return sum(count / ratios[kind] for kind, count in per_class.items())


def estimate_tokens(text: str, tokens: TokensCfg) -> int:
    """Estimated token count of a piece of text."""
    return math.ceil(_token_cost(text, tokens))


def _prefix_len(text: str, budget: float, tokens: TokensCfg, from_end: bool = False) -> int:
    """How many characters from the start (or end) of text fit in `budget` tokens."""
    ratios = _ratios(tokens)
    # No character costs less than 1 / max ratio, so this many characters always overshoot.
    window = min(len(text), int(budget * max(ratios.values())) + 1)
    chars = text[-window:][::-1] if from_end else text[:window]
    spent = 0.0
    for i, ch in enumerate(chars):
        spent += 1 / ratios[char_class(ch)]
        if spent > budget:
            return i
    return len(chars)


def clip_tokens(text: str, max_tokens: int, tokens: TokensCfg) -> str:
    """Cut text to about max_tokens estimated tokens, keeping the start and the end."""
    if max_tokens <= 0:
        return ""
    if _token_cost(text, tokens) <= max_tokens:
        return text
    if max_tokens <= 10:
        return text[:_prefix_len(text, max_tokens, tokens)]
    head = _prefix_len(text, max_tokens * 0.7 - 1, tokens)
    tail = _prefix_len(text, max_tokens * 0.3 - 1, tokens, from_end=True)
    return text[:head] + " ... " + (text[-tail:] if tail else "")


# --- the request -------------------------------------------------------------

def extract_features(body: dict, tokens: TokensCfg) -> RequestFeatures:
    metadata = body.get("metadata")
    # A metadata that is present but not an object is refused by request_checks; if it
    # ever gets here, the request is treated as private so the flag fails closed.
    unreadable_metadata = metadata is not None and not isinstance(metadata, dict)
    if not isinstance(metadata, dict):
        metadata = {}

    messages = body.get("messages")
    if not isinstance(messages, list):
        messages = []

    cost = 0.0
    images = files = audio = 0
    message_count = 0
    for message in messages:
        if not isinstance(message, dict):
            continue
        message_count += 1
        text, n_images = part_text(message.get("content"))
        cost += _token_cost(text, tokens)
        images += n_images
        n_files, n_audio = attachment_counts(message.get("content"))
        files += n_files
        audio += n_audio
        if message.get("tool_calls"):
            cost += _token_cost(json.dumps(message["tool_calls"], default=str), tokens)
    for key in ("tools", "functions", "response_format"):
        if body.get(key):
            cost += _token_cost(json.dumps(body[key], default=str), tokens)

    est_input = (
        math.ceil(cost)
        + message_count * tokens.per_message_overhead
        + images * tokens.image_tokens
        + files * tokens.file_tokens
        + audio * tokens.audio_tokens
    )

    # The first of the two limits that is set: a null max_completion_tokens must not hide max_tokens.
    max_out = next(
        (body[k] for k in ("max_completion_tokens", "max_tokens") if body.get(k) is not None), None
    )
    if not isinstance(max_out, int) or isinstance(max_out, bool) or max_out < 0:
        max_out = tokens.default_max_output_tokens

    model = body.get("model")
    model = model if isinstance(model, str) else ""
    if model.strip().lower() == AUTO:
        model = AUTO
    return RequestFeatures(
        model=model,
        app=_as_str(metadata.get("app")),
        conversation_id=_as_str(metadata.get("conversation_id")),
        task_type=_as_label(metadata.get("task_type")),
        difficulty=_as_label(metadata.get("difficulty")),
        private=unreadable_metadata or is_private(metadata.get("private")),
        has_image=images > 0,
        est_input_tokens=est_input,
        max_output_tokens=max_out,
        stream=body.get("stream") is True,
        client_model_lists={key: body[key] for key in MODEL_LIST_FIELDS if key in body},
        mode=_as_label(metadata.get("mode")),
    )


# --- what the classifier and the signals see ---------------------------------

def last_user_text(messages: list, max_chars: Optional[int] = None) -> str:
    """The text of the last user turn, clipped to max_chars when given."""
    for message in reversed(messages):
        if isinstance(message, dict) and message.get("role") == "user":
            text = part_text(message.get("content"))[0]
            return _clip_chars(text, max_chars) if max_chars is not None else text
    return ""


def _clip_chars(text: str, max_chars: int) -> str:
    """Cut text to max_chars, keeping the start and the end."""
    if len(text) <= max_chars:
        return text
    if max_chars <= 20:
        return text[:max_chars]
    head = int(max_chars * 0.7)
    tail = max_chars - head - 5
    return text[:head] + " ... " + text[-tail:]


def first_system_text(messages: list) -> str:
    """The text of the first system (or developer) message, which often says what the task is."""
    for message in messages:
        if isinstance(message, dict) and message.get("role") in ("system", "developer"):
            return part_text(message.get("content"))[0].strip()
    return ""


def classifier_excerpt(messages: list, history_turns: int, max_tokens: int, tokens: TokensCfg) -> str:
    """The last user turn plus up to `history_turns` earlier turns, cut to max_tokens.

    The cut is by estimated tokens, so a Japanese or log-heavy turn is cut as
    hard as the classifier's context needs. Images are replaced by a marker: the
    classifier only ever sees text.
    """
    turns: list[tuple[str, str]] = []
    for message in messages:
        if not isinstance(message, dict) or message.get("role") not in ("user", "assistant"):
            continue
        text, n_images = part_text(message.get("content"))
        if n_images:
            text = (text + "\n" if text else "") + "[image]" * n_images
        turns.append((message["role"], text))

    last_user = max((i for i, (role, _) in enumerate(turns) if role == "user"), default=None)
    if last_user is None:
        return ""
    earlier = turns[max(0, last_user - history_turns):last_user]

    # The last user turn gets first call on the budget; earlier turns share what is left.
    last_text = clip_tokens(turns[last_user][1], max_tokens, tokens)
    remaining = max_tokens - estimate_tokens(last_text, tokens)
    kept: list[tuple[str, str]] = []
    for role, text in reversed(earlier):
        if remaining <= 0:
            break
        clipped = clip_tokens(text, remaining, tokens)
        kept.append((role, clipped))
        remaining -= estimate_tokens(clipped, tokens)
    kept.reverse()

    lines = [f"[{role}] {neutralise_turn(text)}" for role, text in kept]
    lines.append(f"[user, last turn] {neutralise_turn(last_text)}")
    return "\n".join(lines)


# Any character a model may read as a line break, so a turn cannot start a line of its own.
_LINE_START = re.compile(r"(\A|[\n\r\v\f\x1c\x1d\x1e\x85\u2028\u2029])(\s*)\[")


def neutralise_turn(text: str) -> str:
    """Stop a turn's text from faking the excerpt's structure.

    Every "<" becomes "&lt;", so no tag can be opened or closed in any spelling,
    and a "[" that starts a line (after any spaces) is escaped as "\\[", so no
    line can pose as a turn marker such as "[user, last turn]". The text stays readable.
    """
    text = text.replace("<", "&lt;")
    return _LINE_START.sub(lambda m: m.group(1) + m.group(2) + "\\[", text)
