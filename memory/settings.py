"""Every number the memory package uses. Defaults can be changed by environment variable."""

from __future__ import annotations

import os
from dataclasses import dataclass, fields


@dataclass(frozen=True)
class MemorySettings:
    """Field ``x_y`` is read from the environment variable ``MEMORY_X_Y``."""

    # One request to the routes. A paste of 200,000 characters is about 45 chunks.
    max_request_kb: int = 1024
    max_request_chunks: int = 50
    max_output_tokens: int = 8000
    max_chunk_tokens: int = 1500
    max_candidates_per_chunk: int = 50
    extract_attempts: int = 2
    extract_timeout_s: int = 60
    retry_wait_ms: int = 1000
    retry_wait_max_ms: int = 20000
    outage_chunks: int = 3  # after so many outages or refusals in a row the rest is not tried
    extract_deadline_s: int = 600  # after this no new piece is started; the finished ones are returned
    max_new_spaces: int = 3
    rerank_top: int = 40
    rerank_text_tokens: int = 300
    rerank_question_tokens: int = 500
    rerank_timeout_ms: int = 2500
    # Search. The memory pack calls these RETRIEVAL_K_PER_SEARCH, RETRIEVAL_RRF_K and RETRIEVAL_MAX_QUERIES.
    search_k: int = 40
    search_rrf_k: int = 60
    search_max_queries: int = 5
    index_batch: int = 100
    # Lists and exports.
    list_page_max: int = 100
    export_max_memories: int = 5000
    # Chat history. The caller sets the ceiling; these divide it.
    history_page_size: int = 50
    history_recent_percent: int = 60
    history_always_keep: int = 4
    history_recall_limit: int = 10
    website_history_tokens: int = 1000
    summary_block_turns: int = 20
    summary_tokens: int = 400
    summary_timeout_s: int = 60
    summary_input_tokens: int = 12000
    summary_max_turns: int = 200
    document_chunk_tokens: int = 400
    # Capture from chat, and opening the originals behind a short memory.
    capture_min_chars: int = 20
    capture_context_messages: int = 4
    originals_tokens: int = 600
    # Provider exports.
    import_max_file_mb: int = 50
    # One optional read from the backend, such as a search in old turns.
    store_timeout_ms: int = 2000

    def __post_init__(self) -> None:
        for field in fields(self):
            value = getattr(self, field.name)
            minimum = 0 if field.name == "max_new_spaces" else 1
            if type(value) is not int or value < minimum:
                raise ValueError(f"{field.name} must be a whole number of at least {minimum}")
        if self.history_recent_percent > 100:
            raise ValueError("history_recent_percent must be at most 100")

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
