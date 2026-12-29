"""Offline token estimate."""

from __future__ import annotations

import math
import re


def count_tokens(text: str) -> int:
    """At least one token per 3 UTF-8 bytes and per word or symbol.

    Same rule as FloBrain's ``memory.context_assembler`` estimate, so both sides
    agree on what fits.
    """
    if not text:
        return 0
    return max(math.ceil(len(text.encode("utf-8", "surrogatepass")) / 3), len(re.findall(r"\w+|[^\w\s]", text)))
