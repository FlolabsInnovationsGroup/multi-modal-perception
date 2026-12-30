"""Safe reading of files from an unpacked export. Shared by the adapters."""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, TextIO

_UNSTORABLE = re.compile("[\x00\ud800-\udfff]")  # not valid in UTF-8 text columns
_SPACE = re.compile(r"[ \t\r\n]*")
_BLOCK = 1024 * 1024
# Lists and objects take far more memory than their text: 50 MB of "[],[],[]" would become more than 1 GB.
MAX_JSON_PARTS = 3_000_000


class Refused(Exception):
    """A file that is not read. The message is a reason code."""


def is_storable(text: str) -> bool:
    """False for text a database refuses: with a null sign, or half an emoji."""
    return _UNSTORABLE.search(text) is None


def clean(text: str) -> str:
    return _UNSTORABLE.sub("\ufffd", text).strip()


def is_safe(entry: str) -> bool:
    """A plain relative path. A colon covers drive letters and Windows alternate streams."""
    return not any(ch in entry for ch in "\\:\x00") and all(part not in ("", ".", "..") for part in entry.split("/"))


def locate(root: str, entry: str) -> Path:
    """The file inside ``root``. Raises ``Refused`` when the path, or a link behind it, leads outside."""
    if not is_safe(entry):
        raise Refused("unsafe_path")
    try:
        base = Path(root).resolve(strict=True)
        path = (base / entry).resolve(strict=True)
    except (OSError, ValueError, RuntimeError):
        raise Refused("unreadable_file") from None
    if not path.is_relative_to(base):
        raise Refused("unsafe_path")
    return path


def iso_time(value: object) -> datetime:
    """Raises ``ValueError`` or ``OverflowError`` unless this is a moment with a time zone that exists in UTC."""
    moment = datetime.fromisoformat(value) if isinstance(value, str) else None
    if moment is None or moment.tzinfo is None:
        raise ValueError("not a timestamp")
    moment.astimezone(timezone.utc)  # a store does this too, and must not fail on year 0 or 10000
    return moment


def read_array(file: TextIO, max_item_chars: int) -> Iterator[Any]:
    """The items of one JSON list, one after another, so that a large export never fills the memory.

    Raises ``Refused`` when the file is not one complete list, or when one item is longer than allowed
    or has far too many parts.
    Items before the broken place have been yielded by then: count first, use later.
    """
    decoder = json.JSONDecoder()
    text, place, ended = "", 0, False

    def more() -> None:
        nonlocal text, place, ended
        # At least doubling what is held keeps the repeated reading of a long item in line with its length.
        block = file.read(max(_BLOCK, len(text) - place))
        text, place, ended = text[place:] + block, 0, not block
        if len(text) > MAX_JSON_PARTS and sum(map(text.count, ",[{")) > MAX_JSON_PARTS:
            raise Refused("too_large_conversation")

    def next_sign() -> str:
        nonlocal place
        while True:
            place = _SPACE.match(text, place).end()
            if place < len(text) or ended:
                return text[place : place + 1]
            more()

    if next_sign() != "[":
        raise Refused("not_a_list")
    place += 1
    first = True
    while (sign := next_sign()) != "]":
        if not first:
            if sign != ",":
                raise Refused("broken_json_file")
            place += 1
            next_sign()
        while True:
            try:
                item, end = decoder.raw_decode(text, place)
                if end < len(text) or ended:  # a number at the very end may go on in the next block
                    break
            except RecursionError:
                raise Refused("broken_json_file") from None
            except ValueError:
                if ended:
                    raise Refused("broken_json_file") from None
            if len(text) - place > max_item_chars:
                raise Refused("too_large_conversation")
            more()
        place, first = end, False
        yield item
    place += 1
    if next_sign():
        raise Refused("broken_json_file")
