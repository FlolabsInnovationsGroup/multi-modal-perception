"""Offline token estimate."""

from __future__ import annotations

import math
import re

_NUMBER = re.compile(r"\d+(?:[.,' \u00a0\u202f]\d{3}(?!\d)|[.,]\d+)*")
_NUMBER_SIGNS = ".,' \u00a0\u202f"


def count_tokens(text: str) -> int:
    """At least one token per 3 UTF-8 bytes and per word or symbol.

    Same rule as FloBrain's ``memory.context_assembler`` estimate, so both sides
    agree on what fits.
    """
    if not text:
        return 0
    return max(math.ceil(len(text.encode("utf-8", "surrogatepass")) / 3), len(re.findall(r"\w+|[^\w\s]", text)))


def fitting_end(text: str, start: int, budget: int) -> int:
    """Furthest end so that ``text[start:end]`` fits. Always moves by at least one character."""
    low, high = start + 1, min(len(text), start + 3 * budget)  # a character costs a third of a token or more
    while low < high:
        middle = (low + high + 1) // 2
        if count_tokens(text[start:middle]) <= budget:
            low = middle
        else:
            high = middle - 1
    return low


def cut(text: str, budget: int) -> str:
    """The start of the text, at most ``budget`` tokens."""
    return text[: fitting_end(text, 0, budget)] if text else text


def number_across(text: str, at: int) -> tuple[int, int]:
    """Start and end of the number that a cut at this position would split, else the position."""
    begin = at
    while begin and (text[begin - 1].isdecimal() or text[begin - 1] in _NUMBER_SIGNS):
        begin -= 1
    for number in _NUMBER.finditer(text, begin):
        if number.start() >= at:
            break
        if number.end() > at:
            return number.span()
    return at, at
