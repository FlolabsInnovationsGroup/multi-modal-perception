"""Fills the vectors of approved memories, in a background job after the commit (memory pack R4).

The keyword column ``search`` is computed by the database. It should be empty for every memory that is
not active, ``CASE WHEN status = 'active' THEN to_tsvector(...) END``, so that a revoke clears it at once.
"""

from __future__ import annotations

import logging

from memory.database import Database
from memory.search.hybrid import MEMORY_TEXT, Embed, vector_literal
from memory.settings import MemorySettings

logger = logging.getLogger(__name__)


def fill_embeddings(db: Database, embed: Embed, settings: MemorySettings | None = None) -> int:
    """One batch of memories without a vector. Returns how many got one; call again until it returns 0.

    A memory that was edited or revoked while its vector was being made is left for the next run: the
    vector belongs to the old text. Raises what ``embed`` raises, so that the job is tried again.
    """
    settings = settings or MemorySettings.from_env()
    rows = db.query(
        f"SELECT id, version, {MEMORY_TEXT} AS text FROM um_memories "
        "WHERE status = 'active' AND embedding IS NULL ORDER BY created_at, id LIMIT %(limit)s",
        {"limit": settings.index_batch},
    )
    if not rows:
        return 0
    vectors = [vector_literal(vector) for vector in embed([row["text"] for row in rows])]
    if len(vectors) != len(rows):
        raise ValueError("wrong number of embeddings")
    filled = sum(
        db.execute(
            "UPDATE um_memories SET embedding = %(vector)s::vector "
            "WHERE id = %(id)s AND version = %(version)s AND status = 'active' AND embedding IS NULL",
            {"vector": vector, "id": row["id"], "version": row["version"]},
        )
        for row, vector in zip(rows, vectors)
    )
    logger.info("Memory index: %d of %d vectors written", filled, len(rows))
    return filled
