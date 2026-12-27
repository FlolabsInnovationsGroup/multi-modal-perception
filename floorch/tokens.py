"""How long a text is for a model, in tokens: one count for all of FloOrch, so that a package, a budget and
a prompt are measured the same way.

The built-in count is an estimate by kind of character. It asks no tokenizer and no network, and it is
careful where a guess by length is far too low: tables, logs, ids and text that is not in Latin letters.
A server that has the real count hands it in once, when it starts: `use_counter(count_tokens)` (guide p16).
"""
from __future__ import annotations

import re
from typing import Callable, Optional

# About one token each: a word or a piece of a long one, up to three digits, a sign, a line break.
PIECE_RE = re.compile(r"[A-Z]?[a-z]{1,6}|[A-Z]{1,4}|[0-9]{1,3}|[^\w\s]|_|\n+|[^\S\n]{2,}")
FOREIGN_RE = re.compile(r"[^\W\x00-\x7f]+")      # letters and digits outside ASCII, which cost more, by script
SCRIPTS = (                                      # tokens for one letter
    (re.compile("[\u0080-\u024f\u1e00-\u1eff]"), 1.0),                             # Latin with accents
    (re.compile("[\u0370-\u058f\u10a0-\u10ff\u1f00-\u1fff]"), 0.5),                # Greek, Cyrillic, Armenian, Georgian
    (re.compile("[\u1100-\u11ff\u2e80-\ud7ff\uf900-\ufaff\uff66-\uffdc]"), 1.0),   # Chinese, Japanese, Korean
)
OTHER_LETTER = 0.8                               # Arabic, Urdu, Hindi, Thai and all the rest
EMOJI_RE = re.compile("[\U00010000-\U0010ffff]")
EMOJI_MORE = 2                                   # beside the one it counts as a sign

CUT_MARK = "\n[... cut to fit the context budget ...]\n"
HEAD_SHARE = 0.7                                 # of a text that is cut in the middle, the share its start keeps

_counter: Optional[Callable[[str], int]] = None


def use_counter(count: Optional[Callable[[str], int]]) -> None:
    """Count with `count` from now on, for example FloBrain's shared count_tokens. None: the estimate below."""
    global _counter
    _counter = count


def estimate_tokens(text: str) -> int:
    """The tokens of a text, by the counter that was handed in, or by the estimate. A counter that fails or
    gives something else than a count is not trusted for this text."""
    if not text:
        return 0
    if _counter is not None:
        try:
            count = _counter(text)
            if isinstance(count, int) and not isinstance(count, bool) and count >= 0:
                return count
        except Exception:  # noqa: BLE001 - a count is needed in the middle of an answer; the estimate still stands
            pass
    return _estimate(text)


def _estimate(text: str) -> int:
    pieces = max(len(PIECE_RE.findall(text)), 1)
    if text.isascii():
        return pieces
    foreign, known, more = "".join(FOREIGN_RE.findall(text)), 0, 0.0
    for script, cost in SCRIPTS:
        found = len(script.findall(foreign))
        known, more = known + found, more + cost * found
    return pieces + round(more + OTHER_LETTER * (len(foreign) - known)) + EMOJI_MORE * len(EMOJI_RE.findall(text))


def start_of(text: str, limit: int) -> str:
    """The start of a text, at most `limit` tokens."""
    return _cut(text, limit, lambda keep: text[:keep])


def end_of(text: str, limit: int) -> str:
    """The end of a text, at most `limit` tokens."""
    return _cut(text, limit, lambda keep: text[len(text) - keep:])


def _cut(text: str, limit: int, part: Callable[[int], str]) -> str:
    """The longest part that a few looks find: each one takes off what is over by its share of the length."""
    if limit <= 0:
        return ""
    keep, total = len(text), estimate_tokens(text)
    while total > limit and keep:
        keep = min(keep * limit // total, keep - 1)
        total = estimate_tokens(part(keep))
    return part(keep) if keep else ""


def trim_to_tokens(text: str, budget: int) -> str:
    """Cut text to at most `budget` tokens, keeping its start and its end."""
    if budget <= 0:
        return ""
    if estimate_tokens(text) <= budget:
        return text
    room = budget - estimate_tokens(CUT_MARK)
    if room <= 1:                      # no room for the mark: only its start
        return start_of(text, budget)
    head = start_of(text, max(int(room * HEAD_SHARE), 1))
    return head + CUT_MARK + end_of(text[len(head):], room - estimate_tokens(head))
