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
    """Makes the vector of every memory that waits for one, oldest first. Returns how many were made.

    Run it after a memory was approved or its text was changed, outside a transaction: each vector is saved at
    once. A memory that is edited meanwhile gets the vector of its new text. A text for which ``embed`` raises
    ``ValueError`` or returns no usable vector is skipped until the next run, so that it cannot hold up the
    others. Raises ``ValueError`` when that is so for a whole batch, and anything else that ``embed`` raises.
    """
    settings = settings or MemorySettings.from_env()
    filled, refused = 0, []
    while True:
        skip = {f"skip_{number}": key for number, key in enumerate(refused)}
        without = f" AND id NOT IN ({', '.join(f'%({name})s' for name in skip)})" if skip else ""
        rows = db.query(
            f"SELECT id, version, {MEMORY_TEXT} AS text FROM um_memories "
            f"WHERE status = 'active' AND embedding IS NULL{without} ORDER BY created_at, id LIMIT %(limit)s",
            {**skip, "limit": settings.index_batch},
        )
        if not rows:
            logger.info("Memory index: %d vectors written, %d texts refused", filled, len(refused))
            return filled
        vectors = _vectors(embed, [row["text"] for row in rows])
        if not any(vectors):
            raise ValueError("no usable embedding for a whole batch")
        for row, vector in zip(rows, vectors):
            if vector is None:
                logger.warning("Memory index: no usable embedding for memory %s", row["id"])
                refused.append(str(row["id"]))
                continue
            filled += db.execute(
                "UPDATE um_memories SET embedding = %(vector)s::vector "
                "WHERE id = %(id)s AND version = %(version)s AND status = 'active' AND embedding IS NULL",
                {"vector": vector, "id": row["id"], "version": row["version"]},
            )


def _vectors(embed: Embed, texts: list[str]) -> list[str | None]:
    """One vector for each text. When a batch fails, one bad text can be the cause: then each is tried alone."""
    try:
        vectors = [vector_literal(vector) for vector in embed(texts)]
        if len(vectors) != len(texts):
            raise ValueError("wrong number of embeddings")
        return vectors
    except ValueError:
        return [_vectors(embed, [text])[0] for text in texts] if len(texts) > 1 else [None]
