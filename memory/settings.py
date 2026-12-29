"""Every number the memory package uses. Defaults can be changed by environment variable."""

from __future__ import annotations

import os
from dataclasses import dataclass, fields


@dataclass(frozen=True)
class MemorySettings:
    """Field ``x_y`` is read from the environment variable ``MEMORY_X_Y``."""

    max_chunk_tokens: int = 1500
    max_candidates_per_chunk: int = 50
    extract_attempts: int = 2
    extract_timeout_s: int = 60
    max_new_spaces: int = 3
    rerank_top: int = 40
    rerank_text_tokens: int = 300
    rerank_question_tokens: int = 500
    rerank_timeout_ms: int = 2500

    def __post_init__(self) -> None:
        for field in fields(self):
            value = getattr(self, field.name)
            minimum = 0 if field.name == "max_new_spaces" else 1
            if type(value) is not int or value < minimum:
                raise ValueError(f"{field.name} must be a whole number of at least {minimum}")

    @classmethod
    def from_env(cls) -> "MemorySettings":
        values = {}
        for field in fields(cls):
            raw = os.environ.get(f"MEMORY_{field.name.upper()}", "").strip()
            if raw:
                try:
                    values[field.name] = int(raw)
                except ValueError:
                    raise ValueError(f"MEMORY_{field.name.upper()} must be a whole number") from None
        return cls(**values)
