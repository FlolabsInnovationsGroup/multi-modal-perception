"""Two searches per question and index, merged by rank (memory pack R5, guide of 21 December page 10).

The access conditions are part of each SQL statement: a row the caller may not see is never read.
The SQL needs Postgres with pgvector and the tables of the memory pack (03-CONTRACTS 9).
"""

from __future__ import annotations

import logging
import math
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from memory.access.context import MAIN_CHAT, ORGANIZATION, PERSONAL_DATA, SEARCH, AuthContext, require_scope
from memory.access.filters import (
    DOCUMENTS, HISTORY, KNOWLEDGE, MEMORIES, Where, documents, equals, history, knowledge, memories, one_of,
)
from memory.database import Database
from memory.imports.files import clean
from memory.ranking.rerank import RankItem
from memory.settings import MemorySettings

logger = logging.getLogger(__name__)

EMBEDDING_SIZE = 384
VECTOR, KEYWORD = "vector", "keyword"
KEYWORD_ONLY = "keyword_only"  # the fallback when no vector could be made

Embed = Callable[[list[str]], Sequence[Sequence[float]]]

TABLES = {
    MEMORIES: "um_memories", KNOWLEDGE: "rt_knowledge_chunks",
    HISTORY: "rt_history_chunks", DOCUMENTS: "rt_document_chunks",
}
# What a found row says, and which columns come with it.
MEMORY_TEXT = "subject || ' ' || predicate || ' ' || value"
_ROWS = {
    MEMORIES: f"{MEMORY_TEXT} AS text, data_class, sensitivity, version",
    KNOWLEDGE: "text, data_class, file_path, heading_path, stale",
    HISTORY: "text, chat_id, first_message_id, last_message_id",
    DOCUMENTS: "text, document_id",
}


@dataclass(frozen=True)
class SearchPlan:
    """What to look for. The router (seat M3) makes it.

    Everything narrows the search, with one exception: ``files`` opens these files of the user to a buddy.
    """

    indexes: tuple[str, ...]
    queries: tuple[str, ...]
    spaces: tuple[str, ...] | None = None  # areas of life; None: all the caller may see
    files: tuple[Any, ...] = ()  # ids of files; for a buddy, only those the user handed over in this call
    chat_id: int | None = None  # old turns of this chat only


@dataclass(frozen=True)
class Hit:
    key: str  # "memories:<row id>"
    index: str
    query: str  # the user's words: never write it to a log
    kind: str  # "vector" | "keyword"
    rank: int  # from 1
    score: float
    row_id: str


@dataclass(frozen=True)
class SearchResult:
    lists: tuple[tuple[Hit, ...], ...]
    fallback: str | None = None  # None | "keyword_only"


@dataclass(frozen=True)
class Merged:
    key: str
    index: str
    row_id: str
    score: float
    trail: tuple[Hit, ...]  # every search that found it


@dataclass(frozen=True)
class Found:
    """One result with its text, read again under the same access conditions."""

    key: str
    index: str
    row_id: str
    score: float
    text: str
    data_class: int
    may_leave: bool  # False: this text must not go to an outside AI model
    source: Mapping[str, Any] = field(default_factory=dict)


# A word with a digit is taken for a code or an id: E-4471, 10.0.0.7, CS50. Not for these: 3pm, 2nd, 15kg.
_WORD = re.compile(r"[^\s\"“”„«»()\[\]{}<>,;!?]+")
_QUOTED = re.compile(r"[\"“„«]([^\"“”„«»]{1,200})[\"”“»]")
_MEASURE = re.compile(r"(?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+(?:[.,:][0-9]+)?)(?:[a-z]{1,2}|[%€$£°])?|[$€£][0-9.,]+", re.IGNORECASE)
MAX_PHRASES = 10
# A pasted text is no question, and Postgres refuses a search with thousands of words.
MAX_WORDS, MAX_WORD_LENGTH = 50, 200


def keyword_text(query: str) -> str:
    """The query for ``websearch_to_tsquery``.

    Quoted text, ids and codes become exact phrases, any of which may match: one unknown word of the
    question must not hide the code. Otherwise any of the plain words: Postgres would ask for all of them, and no
    memory holds every word of an ordinary question. Rows with more of the words still come first.
    """
    phrases = [" ".join(match[1].split()) for match in _QUOTED.finditer(query)]
    for match in _WORD.finditer(_QUOTED.sub(" ", query)):
        word = match[0].strip(".:'’`*_-/\\")
        if len(word) > MAX_WORD_LENGTH:
            continue
        if any(ch.isdigit() for ch in word) and (not _MEASURE.fullmatch(word) or (word.isdigit() and len(word) >= 5)):
            phrases.append(word)
    phrases = [phrase for phrase in dict.fromkeys(phrases) if any(ch.isalnum() for ch in phrase)][:MAX_PHRASES]
    if phrases:
        return " OR ".join(f'"{phrase}"' for phrase in phrases)
    words = [match[0].lstrip("-") for match in _WORD.finditer(query) if len(match[0]) <= MAX_WORD_LENGTH]
    return " OR ".join([word for word in words if word and word.lower() != "or"][:MAX_WORDS])


def vector_literal(vector: Sequence[float]) -> str:
    """How pgvector reads a vector. Raises ``ValueError`` for a wrong size or a value that is not a number."""
    numbers = [float(value) for value in vector]
    if len(numbers) != EMBEDDING_SIZE or not all(map(math.isfinite, numbers)):
        raise ValueError("not a usable embedding")
    return "[" + ",".join(map(repr, numbers)) + "]"


def access(index: str, ctx: AuthContext, plan: SearchPlan, now: datetime) -> Where:
    """The caller's conditions for one index. An index that does not exist is an error, not an open door."""
    if index == MEMORIES:
        return memories(ctx, plan.spaces) & Where("(expires_at IS NULL OR expires_at > %(now)s)", {"now": now})
    if index == KNOWLEDGE:
        return knowledge(ctx)
    if index == HISTORY:
        return history(ctx) if plan.chat_id is None else history(ctx) & equals("chat_id", plan.chat_id)
    if index == DOCUMENTS:
        return documents(ctx, plan.files)
    raise ValueError("unknown index")


def rrf(lists: Sequence[Sequence[Hit]], k: int) -> list[Merged]:
    """One list out of many: every place in a list adds 1 / (k + rank). Equal scores are ordered by key."""
    trails: dict[str, list[Hit]] = {}
    for hits in lists:
        for hit in hits:
            trails.setdefault(hit.key, []).append(hit)
    merged = [
        Merged(key, trail[0].index, trail[0].row_id, sum(1 / (k + hit.rank) for hit in trail), tuple(trail))
        for key, trail in trails.items()
    ]
    return sorted(merged, key=lambda item: (-item.score, item.key))


class HybridSearch:
    def __init__(self, db: Database, embed: Embed, settings: MemorySettings | None = None) -> None:
        self._db = db
        self._embed = embed
        self._settings = settings or MemorySettings.from_env()

    def run(self, plan: SearchPlan, ctx: AuthContext, *, now: datetime | None = None) -> SearchResult:
        """Both searches for every query on every index. Raises ``AuthzError`` before anything is read.

        Without vectors the keyword search still runs, and ``fallback`` says so. A database error is raised:
        an outage must not look like "nothing found".
        """
        require_scope(ctx, SEARCH)
        now = now or datetime.now(timezone.utc)
        queries = list(dict.fromkeys(filter(None, map(clean, plan.queries))))  # without signs the database refuses
        queries = queries[: self._settings.search_max_queries]
        indexes = list(dict.fromkeys(plan.indexes))
        conditions = {index: access(index, ctx, plan, now) for index in indexes}
        vectors = self._vectors(queries)
        lists = []
        for index in indexes:
            for number, query in enumerate(queries):
                if vectors:
                    lists.append(self._vector_search(index, query, vectors[number], conditions[index]))
                lists.append(self._keyword_search(index, query, conditions[index]))
        return SearchResult(tuple(lists), KEYWORD_ONLY if queries and not vectors else None)

    def merge(self, result: SearchResult) -> list[Merged]:
        """The best of all lists, as many as the reranker reads."""
        return rrf(result.lists, self._settings.search_rrf_k)[: self._settings.rerank_top]

    def load(
        self, merged: Sequence[Merged], plan: SearchPlan, ctx: AuthContext, *, now: datetime | None = None
    ) -> list[Found]:
        """The texts, best first. Reads with the access conditions again: what was deleted meanwhile is gone.

        ``source["evidence"]`` of a memory says where it comes from: ids only, never the quoted words.
        """
        require_scope(ctx, SEARCH)
        now = now or datetime.now(timezone.utc)
        rows: dict[str, Mapping[str, Any]] = {}
        for index in dict.fromkeys(item.index for item in merged):
            ids = {f"id_{n}": item.row_id for n, item in enumerate(merged) if item.index == index}
            where = access(index, ctx, plan, now) & Where(f"id IN ({', '.join(f'%({name})s' for name in ids)})", ids)
            sql = f"SELECT id, {_ROWS[index]} FROM {TABLES[index]} WHERE {where.sql}"
            found = self._db.query(sql, where.params)
            if index == MEMORIES and found:
                evidence = self._evidence([str(row["id"]) for row in found], ctx)
                found = [{**row, "evidence": evidence.get(str(row["id"]), [])} for row in found]
            rows |= {f"{index}:{row['id']}": row for row in found}
        return [_found(item, rows[item.key], ctx) for item in merged if item.key in rows]

    def _evidence(self, memory_ids: list[str], ctx: AuthContext) -> dict[str, list[dict[str, str]]]:
        """Of memories the caller may see. Only the user's own chat learns which chat and message it was."""
        columns = ("id", "provider", "conversation_id", "message_id") if ctx.reader == MAIN_CHAT else ("id",)
        where = one_of("memory_id", memory_ids)
        found: dict[str, list[dict[str, str]]] = {}
        sql = f"SELECT memory_id, {', '.join(columns)} FROM um_source_evidence WHERE {where.sql} ORDER BY id"
        for row in self._db.query(sql, where.params):
            found.setdefault(str(row["memory_id"]), []).append({name: str(row[name]) for name in columns})
        return found

    def _vectors(self, queries: list[str]) -> list[str]:
        if not queries:
            return []
        try:
            vectors = [vector_literal(vector) for vector in self._embed(queries)]
            if len(vectors) != len(queries):
                raise ValueError("wrong number of embeddings")
            return vectors
        except Exception as exc:  # noqa: BLE001 - keywords alone are better than no answer
            logger.warning("Search runs on keywords only: no embedding (%s)", type(exc).__name__)
            return []

    def _vector_search(self, index: str, query: str, vector: str, where: Where) -> tuple[Hit, ...]:
        # "+ 0" keeps Postgres from using a vector index: that one picks the nearest rows of everybody and filters
        # afterwards, so in a large table a user's own best rows go missing. This way the caller's rows are
        # chosen first and compared exactly, which is also faster for the rows of one person or team.
        distance = "embedding <=> %(vector)s::vector"
        sql = (
            f"SELECT id, 1 - ({distance}) AS score FROM {TABLES[index]} "
            f"WHERE {where.sql} AND embedding IS NOT NULL ORDER BY ({distance}) + 0 LIMIT %(limit)s"
        )
        return self._hits(sql, {**where.params, "vector": vector}, index, query, VECTOR)

    def _keyword_search(self, index: str, query: str, where: Where) -> tuple[Hit, ...]:
        words = keyword_text(query)
        if not words:
            return ()
        tsquery = "websearch_to_tsquery('english', %(words)s)"
        sql = (
            f"SELECT id, ts_rank_cd(search, {tsquery}) AS score FROM {TABLES[index]} "
            f"WHERE {where.sql} AND search @@ {tsquery} ORDER BY score DESC, id LIMIT %(limit)s"
        )
        return self._hits(sql, {**where.params, "words": words}, index, query, KEYWORD)

    def _hits(self, sql: str, params: dict[str, Any], index: str, query: str, kind: str) -> tuple[Hit, ...]:
        rows = self._db.query(sql, {**params, "limit": self._settings.search_k})
        return tuple(
            Hit(f"{index}:{row['id']}", index, query, kind, rank, float(row["score"]), str(row["id"]))
            for rank, row in enumerate(rows, 1)
        )


def _found(item: Merged, row: Mapping[str, Any], ctx: AuthContext) -> Found:
    data_class = row.get("data_class", PERSONAL_DATA)  # no label means personal
    source = {name: value for name, value in row.items() if name not in ("id", "text", "data_class", "sensitivity")}
    if ctx.space_kind == ORGANIZATION and item.index == MEMORIES:
        source["org_id"] = ctx.org_id
    may_leave = row.get("sensitivity") != "private_only" and data_class <= PERSONAL_DATA
    return Found(item.key, item.index, item.row_id, item.score, row["text"], data_class, may_leave, source)


def rank_items(found: Sequence[Found]) -> list[RankItem]:
    """For the reranker (``memory.ranking.rerank.order`` or ``POST /memory/rank``): private text stays here."""
    return [RankItem(item.key, item.text, item.may_leave) for item in found]
