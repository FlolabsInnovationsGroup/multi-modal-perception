"""The tables seat M2's code reads, with invented data, for the tests.

SQLite by default: it runs the real SQL and its access conditions, with stand-ins for what only
Postgres has (vectors, full-text search, JSON operators). To run the same tests on a real Postgres
with pgvector, set MEMORY_TEST_DATABASE_URL and install psycopg or psycopg2. Everything happens in one
transaction that is always rolled back, so nothing is left behind.
"""

import contextlib
import hashlib
import json
import math
import os
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from uuid import UUID, uuid4

from memory.access.resolve import BuddyGrant, OrgSpace

URL = os.environ.get("MEMORY_TEST_DATABASE_URL", "")
NOW = datetime(2027, 1, 10, 12, 0, tzinfo=timezone.utc)

TEXT = "subject || ' ' || predicate || ' ' || value"
# Names as in 03-CONTRACTS 3 and 9. {uuid}, {vector}, {json}, {time} and {search} differ by database.
SCHEMA = """
CREATE TABLE um_memories (
  id {uuid} PRIMARY KEY, space_id {uuid} NOT NULL, kind text NOT NULL, subject text NOT NULL, predicate text NOT NULL,
  value text NOT NULL, language text NOT NULL, status text NOT NULL, sensitivity text NOT NULL, data_class smallint NOT NULL,
  category text NOT NULL, verification_status text NOT NULL, confidence float NOT NULL, valid_from {time}, valid_until {time},
  observed_at {time}, version integer NOT NULL, tags {json} NOT NULL, expires_at {time}, created_at {time} NOT NULL,
  updated_at {time} NOT NULL, embedding {vector},
  search {tsvector} GENERATED ALWAYS AS (CASE WHEN status = 'active' THEN {memory_search} END) STORED);
CREATE TABLE um_import_jobs (id {uuid} PRIMARY KEY, method text NOT NULL);
CREATE TABLE um_source_evidence (
  id {uuid} PRIMARY KEY, memory_id {uuid} NOT NULL, import_job_id {uuid}, provider text NOT NULL, source_record_id text NOT NULL,
  conversation_id text NOT NULL, message_id text NOT NULL, span_start integer, span_end integer, quote text NOT NULL,
  source_timestamp {time}, retention_state text NOT NULL);
CREATE TABLE um_memory_candidates (
  id {uuid} PRIMARY KEY, space_id {uuid} NOT NULL, status text NOT NULL, value text NOT NULL, evidence {json} NOT NULL,
  committed_memory_id {uuid});
CREATE TABLE um_memory_events (
  id {serial}, space_id {uuid} NOT NULL, event_type text NOT NULL, actor_id {uuid}, memory_id {uuid}, payload {json} NOT NULL,
  created_at {time} NOT NULL);
CREATE TABLE rt_knowledge_chunks (
  id {serial}, file_path text NOT NULL, heading_path text NOT NULL, folder text NOT NULL, team integer, data_class smallint NOT NULL,
  stale boolean NOT NULL, text text NOT NULL, embedding {vector}, search {tsvector} GENERATED ALWAYS AS ({text_search}) STORED);
CREATE TABLE rt_history_chunks (
  id {serial}, chat_kind text NOT NULL, chat_id bigint NOT NULL, owner_id {uuid}, room_id integer, first_message_id bigint NOT NULL,
  last_message_id bigint NOT NULL, text text NOT NULL, embedding {vector},
  search {tsvector} GENERATED ALWAYS AS ({text_search}) STORED);
CREATE TABLE rt_document_chunks (
  id {serial}, document_id integer NOT NULL, owner_id {uuid}, room_id integer, text text NOT NULL, embedding {vector},
  search {tsvector} GENERATED ALWAYS AS ({text_search}) STORED);
"""


# --- databases --------------------------------------------------------------------


def _distance(left, right):
    a, b = json.loads(left), json.loads(right)
    return 1 - sum(x * y for x, y in zip(a, b)) / (math.hypot(*a) * math.hypot(*b) or 1)


def _rank(search, words):
    """A small copy of ``websearch_to_tsquery``: "exact phrases", OR, and all of the plain words."""
    if search is None:
        return 0.0
    held = " " + " ".join(re.findall(r"\w+", search.lower())) + " "
    score = 0.0
    for option in re.split(r"\bOR\b", words):
        phrases = re.findall(r'"([^"]*)"', option)
        wanted = [" ".join(re.findall(r"\w+", phrase.lower())) for phrase in phrases]
        wanted += re.findall(r"\w+", re.sub(r'"[^"]*"', " ", option).lower())
        if wanted and all(f" {item} " in held for item in wanted):
            score += sum(held.count(f" {item} ") for item in wanted) / 100
    return score


def _contains(held, wanted):
    """``@>`` for a list of texts, and for a list of objects of which some fields are given."""
    def fits(item, part):
        return part.items() <= item.items() if isinstance(part, dict) and isinstance(item, dict) else item == part

    return all(any(fits(item, part) for item in json.loads(held)) for part in json.loads(wanted))


class SQLiteDatabase:
    kind = "sqlite"
    types = dict(uuid="text", vector="text", json="text", time="text", tsvector="text", serial="integer PRIMARY KEY",
                 memory_search=f"lower({TEXT})", text_search="lower(text)")

    def __init__(self):
        self.db = sqlite3.connect(":memory:", isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.create_function("distance", 2, _distance)
        self.db.create_function("text_rank", 2, _rank)
        self.db.create_function("contains", 2, _contains)
        self.db.executescript(SCHEMA.format(**self.types))
        self.statements, self._depth = [], 0

    def _run(self, sql, params):
        self.statements.append(sql)
        for old, new in (("embedding <=> %(vector)s::vector", "distance(embedding, %(vector)s)"), ("::vector", ""),
                         ("ts_rank_cd(search, websearch_to_tsquery('english', %(words)s))", "text_rank(search, %(words)s)"),
                         ("search @@ websearch_to_tsquery('english', %(words)s)", "text_rank(search, %(words)s) > 0"),
                         ("tags @> %(tags)s::jsonb", "contains(tags, %(tags)s)"),
                         ("evidence @> %(source)s::jsonb", "contains(evidence, %(source)s)"), ("::jsonb", ""),
                         ("jsonb_array_elements_text(tags) AS tag WHERE lower(tag)", "json_each(tags) AS tag WHERE lower(tag.value)")):
            sql = sql.replace(old, new)
        ready = {name: value.isoformat() if isinstance(value, datetime) else str(value) if isinstance(value, UUID) else value
                 for name, value in params.items()}
        return self.db.execute(re.sub(r"%\((\w+)\)s", r":\1", sql), ready)

    def query(self, sql, params):
        return [dict(row) for row in self._run(sql, params)]

    def execute(self, sql, params):
        return self._run(sql, params).rowcount

    @contextlib.contextmanager
    def atomic(self):
        name = f"s{self._depth}"
        self._depth += 1
        self.db.execute(f"SAVEPOINT {name}")
        try:
            yield
        except BaseException:
            self.db.execute(f"ROLLBACK TO {name}")
            raise
        finally:
            self._depth -= 1
            self.db.execute(f"RELEASE {name}")

    def close(self):
        self.db.close()


class PostgresDatabase:
    kind = "postgres"
    types = dict(uuid="uuid", vector="vector(384)", json="jsonb", time="timestamptz", tsvector="tsvector",
                 serial="bigserial PRIMARY KEY", memory_search=f"to_tsvector('english', {TEXT})",
                 text_search="to_tsvector('english', text)")

    def __init__(self):
        try:
            import psycopg as driver
        except ImportError:
            import psycopg2 as driver
        self.db = driver.connect(URL)
        self.statements, self._depth = [], 0
        cursor = self.db.cursor()
        schema = f"memory_test_{uuid4().hex}"
        cursor.execute("CREATE EXTENSION IF NOT EXISTS vector")
        cursor.execute(f"CREATE SCHEMA {schema}")
        cursor.execute(f"SET LOCAL search_path TO {schema}, public")
        cursor.execute(SCHEMA.format(**self.types))
        cursor.execute("CREATE INDEX ON um_memories USING hnsw (embedding vector_cosine_ops)")  # must not be used: see hybrid.py
        cursor.execute("CREATE INDEX ON um_memories USING gin (search)")

    def _run(self, sql, params):
        self.statements.append(sql)
        cursor = self.db.cursor()
        cursor.execute(sql, params)
        return cursor

    def query(self, sql, params):
        cursor = self._run(sql, params)
        names = [column[0] for column in cursor.description]
        return [dict(zip(names, row)) for row in cursor.fetchall()]

    def execute(self, sql, params):
        return self._run(sql, params).rowcount

    @contextlib.contextmanager
    def atomic(self):
        name = f"s{self._depth}"
        self._depth += 1
        cursor = self.db.cursor()
        cursor.execute(f"SAVEPOINT {name}")
        try:
            yield
        except BaseException:
            cursor.execute(f"ROLLBACK TO SAVEPOINT {name}")
            raise
        finally:
            self._depth -= 1
            cursor.execute(f"RELEASE SAVEPOINT {name}")

    def close(self):
        self.db.rollback()
        self.db.close()


def open_database():
    return PostgresDatabase() if URL else SQLiteDatabase()


# --- people -----------------------------------------------------------------------

ANNA, BEN, CARL, DORA, EVE = (UUID(int=n) for n in range(1, 6))
SPACES = {person: UUID(int=100 + n) for n, person in enumerate((ANNA, BEN, CARL, DORA, EVE))}
RED, BLUE = 1, 2  # teams
RED_SPACE, BLUE_SPACE = UUID(int=201), UUID(int=202)
RED_ROOM, LONELY_ROOM = 7, 8


class FakeDirectory:
    """Anna leads the red team with Carl (member) and Dora (intern). Ben leads the blue team. Eve is in none."""

    def __init__(self):
        self.people = dict(SPACES)
        self.roles = {(ANNA, RED): "lead", (CARL, RED): "member", (DORA, RED): "intern", (BEN, BLUE): "lead"}
        self.teams = {RED: OrgSpace(RED_SPACE), BLUE: OrgSpace(BLUE_SPACE)}
        self.rooms = {RED_ROOM: RED, LONELY_ROOM: None}
        self.grants = {}
        self.channels = {"shop": ("public",)}

    def personal_space(self, user_id):
        return self.people.get(user_id)

    def org_space(self, org_id):
        return self.teams.get(org_id)

    def role(self, user_id, org_id):
        return self.roles.get((user_id, org_id)) if user_id in self.people else None

    def team_ids(self, user_id):
        return [org for person, org in self.roles if person == user_id]

    def buddy_grant(self, user_id, buddy_id):
        return self.grants.get((user_id, buddy_id))

    def room_org(self, room_id):
        return self.rooms.get(room_id)

    def channel_folders(self, channel_id):
        return self.channels.get(channel_id)

    def allow(self, user_id, buddy_id="tutor", **changes):
        options = dict(memory_on=True, ceiling=2, spaces=("academics", "work"), reads_personal=True, reads_org=True)
        self.grants[user_id, buddy_id] = BuddyGrant(**options | changes)


# --- rows and a stand-in for the embedding model ------------------------------------

_SAME_MEANING = {"car": "vehicle", "automobile": "vehicle", "drives": "vehicle", "repair": "fix", "broken": "fix"}


def embed(texts):
    """The same numbers for the same words, and for a few words with the same meaning."""
    vectors = []
    for text in texts:
        numbers = [0.0] * 384
        for word in re.findall(r"\w+", text.lower()) or ["-"]:
            digest = hashlib.sha256(_SAME_MEANING.get(word, word).encode()).digest()
            numbers[int.from_bytes(digest[:4], "big") % 384] += 1.0
        vectors.append(numbers)
    return vectors


def literal(text):
    return "[" + ",".join(map(str, embed([text])[0])) + "]"


def insert(db, table, **values):
    names = ", ".join(values)
    marks = ", ".join(f"%({name})s{'::vector' if name == 'embedding' else ''}" for name in values)
    db.execute(f"INSERT INTO {table} ({names}) VALUES ({marks})", values)


def add_memory(db, space_id, value, *, indexed=True, days=0, **changes):
    row = dict(
        id=str(uuid4()), space_id=str(space_id), kind="fact", subject="user", predicate="says", value=value, language="en",
        status="active", sensitivity="normal", data_class=2, category="work", verification_status="explicit", confidence=0.9,
        version=1, tags="[]", created_at=NOW - timedelta(days=30 - days), updated_at=NOW - timedelta(days=30 - days),
    ) | changes
    row["tags"] = row["tags"] if isinstance(row["tags"], str) else json.dumps(row["tags"])
    if indexed:
        row["embedding"] = literal(f"{row['subject']} {row['predicate']} {row['value']}")
    insert(db, "um_memories", **row)
    return row["id"]


def add_evidence(db, memory_id, **changes):
    row = dict(id=str(uuid4()), memory_id=str(memory_id), provider="flobrain", source_record_id="50", conversation_id="50",
               message_id="500", span_start=0, span_end=5, quote="QUOTE", retention_state="retained") | changes
    insert(db, "um_source_evidence", **row)
    return row["id"]


def add_candidate(db, *sources, status="pending", memory_id=None):
    """``sources``: (chat id, message id) of each quote."""
    evidence = [{"provider": "flobrain", "record_id": str(chat), "conversation_id": str(chat), "message_id": str(message), "quote": "QUOTE"}
                for chat, message in sources]
    row = dict(id=str(uuid4()), space_id=str(SPACES[ANNA]), status=status, value="v", evidence=json.dumps(evidence),
               committed_memory_id=memory_id)
    insert(db, "um_memory_candidates", **row)
    return row["id"]


def add_chunk(db, table, text, **values):
    insert(db, table, text=text, embedding=literal(text), **values)


def add_knowledge(db, text, **changes):
    row = dict(file_path="a.md", heading_path="A", folder="public", team=RED, data_class=1, stale=False) | changes
    add_chunk(db, "rt_knowledge_chunks", text, **row)


def add_turn(db, text, first, last=None, *, owner=ANNA, chat_id=50, kind="brain", room=None):
    add_chunk(db, "rt_history_chunks", text, chat_kind=kind, chat_id=chat_id, owner_id=str(owner) if owner else None,
              room_id=room, first_message_id=first, last_message_id=last or first)


class FakeWriter:
    """What M2 needs of the backend's save service (seat M1), over the same tables."""

    def __init__(self, db):
        self.db, self.calls = db, []

    def create_manual(self, ctx, claim, *, tags, actor_id):
        self.calls.append(("create", claim, tags, actor_id))
        return UUID(add_memory(self.db, ctx.space_id, claim["value"], tags=tags))

    def update_memory(self, ctx, memory_id, *, changes, expected_version, actor_id):
        self.calls.append(("update", actor_id))
        sets = ", ".join(f"{name} = %({name})s" for name in changes)
        ready = {name: json.dumps(value) if name == "tags" else value for name, value in changes.items()}
        changed = self.db.execute(
            f"UPDATE um_memories SET {sets}, version = version + 1 WHERE id = %(id)s AND version = %(version)s",
            {**ready, "id": str(memory_id), "version": expected_version})
        if not changed:
            raise RuntimeError("version conflict")

    def revoke_memory(self, ctx, memory_id, *, actor_id):
        self.calls.append(("revoke", actor_id))
        self.db.execute("UPDATE um_memories SET status = 'revoked' WHERE id = %(id)s", {"id": str(memory_id)})
