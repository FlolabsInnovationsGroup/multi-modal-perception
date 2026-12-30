"""List, open, change, export and delete memories (seat M2: S1.6 and R11). Invented data.

Run from the repository root:
    python -m unittest discover -s tests -p "test_memory_records.py"
See tests/memory_store.py for running the same tests on Postgres.
"""

import hashlib
import json
import unittest
from dataclasses import replace
from datetime import timedelta
from uuid import UUID, uuid4

from memory.access.context import NotFound, ScopeDenied
from memory.access.resolve import resolve_org_space, resolve_personal_space
from memory.records.deletion import (
    LostSummary, delete_memory, forget_account, forget_chat, forget_documents, forget_messages,
)
from memory.records.export import ExportTooLarge, build_export, content_hash
from memory.records.queries import (
    InvalidRequest, MemoryFilter, create_memory, from_json, get_evidence, get_history, get_memory, list_memories, search_memories,
    update_memory,
)
from memory.settings import MemorySettings
from tests.memory_store import (
    ANNA, BEN, CARL, NOW, RED, RED_SPACE, SPACES, FakeDirectory, FakeWriter, add_candidate, add_chunk, add_evidence, add_memory, add_turn,
    insert, open_database,
)


class RecordsTests(unittest.TestCase):
    def setUp(self):
        self.db, self.people = open_database(), FakeDirectory()
        self.addCleanup(self.db.close)
        self.writer = FakeWriter(self.db)
        self.anna = resolve_personal_space(ANNA, self.people)
        self.events = []

    def remember(self, value, **changes):
        return add_memory(self.db, SPACES[ANNA], value, **changes)

    def values(self, wanted=MemoryFilter(), **options):
        return [item["value"] for item in list_memories(self.anna, self.db, wanted, now=NOW, **options).items]

    def record(self, ctx, event_type, payload):
        self.events.append((event_type, payload))

    def export(self, ctx=None, **options):
        return build_export(ctx or self.anna, self.db, self.record, now=NOW, **options)


class ListTests(RecordsTests):
    def test_filters(self):
        self.remember("one", kind="goal", tags=["a", "b"], days=1)
        self.remember("two", kind="fact", tags=["b"], category="health", days=2)
        self.remember("three", kind="fact", status="archived", days=3)
        add_memory(self.db, SPACES[BEN], "foreign", tags=["b"])
        for wanted, expected in (
            (MemoryFilter(), ["two", "one"]),  # newest first
            (MemoryFilter(kinds=("goal",)), ["one"]),
            (MemoryFilter(kinds=("goal", "fact")), ["two", "one"]),
            (MemoryFilter(statuses=("archived",)), ["three"]),
            (MemoryFilter(statuses=("active", "archived")), ["three", "two", "one"]),
            (MemoryFilter(spaces=("health",)), ["two"]),
            (MemoryFilter(spaces=("money",)), []),
            (MemoryFilter(tags=("b",)), ["two", "one"]),
            (MemoryFilter(tags=("a", "b")), ["one"]),
            (MemoryFilter(tags=("a",), kinds=("fact",)), []),
        ):
            with self.subTest(wanted=wanted):
                self.assertEqual(self.values(wanted), expected)

    def test_text_search_ignores_case_and_takes_signs_as_they_are(self):
        self.remember("Prefers GREEN tea", days=1)
        self.remember("100% sure_thing", days=2)
        self.remember("x", subject="Lena", tags=["Kitchen"], days=3)
        self.remember("back\\slash", days=4)
        self.remember("quoted", tags=['t"g', "ü\\"], days=5)
        for text, expected in (("green", ["Prefers GREEN tea"]), ("  Tea ", ["Prefers GREEN tea"]), ("lena", ["x"]), ("kitchen", ["x"]),
                               ("100%", ["100% sure_thing"]), ("0% s", ["100% sure_thing"]), ("sure_", ["100% sure_thing"]), ("e_t", ["100% sure_thing"]),
                               ("k\\s", ["back\\slash"]), ("g%n", []), ("n_t", []), ("nothing", []),
                               ("[", []), (",", []), ('"', ['quoted']), ('t"g', ["quoted"]), ("ü\\", ["quoted"])):
            with self.subTest(text=text):
                self.assertEqual([row["value"] for row in search_memories(self.anna, self.db, text, now=NOW)], expected)
        with self.assertRaises(InvalidRequest):
            search_memories(self.anna, self.db, "  ", now=NOW)

    def test_the_text_search_keeps_the_other_filters(self):
        self.remember("tea one"), self.remember("tea two", kind="goal"), self.remember("tea three", tags=["b"])
        self.remember("tea four", status="archived"), self.remember("tea five", category="health")
        for wanted, expected in ((MemoryFilter(kinds=("goal",)), ["tea two"]), (MemoryFilter(tags=("b",)), ["tea three"]),
                                 (MemoryFilter(statuses=("archived",)), ["tea four"]), (MemoryFilter(spaces=("health",)), ["tea five"])):
            self.assertEqual([row["value"] for row in search_memories(self.anna, self.db, "tea", wanted, now=NOW)], expected)

    def test_pages(self):
        for number in range(7):
            self.remember(f"v{number}", days=number)
        page = list_memories(self.anna, self.db, page=2, page_size=3, now=NOW)
        self.assertEqual(([item["value"] for item in page.items], page.total, page.page, page.page_size), (["v3", "v2", "v1"], 7, 2, 3))
        self.assertEqual(self.values(page=4, page_size=3), [])
        self.assertEqual(list_memories(self.anna, self.db, page_size=9999, now=NOW).page_size, 100)
        for options in ({"page": 0}, {"page_size": 0}, {"page": "1"}, {"page_size": True}, {"page": 1.0}, {"page": 10**30}):
            with self.subTest(options=options), self.assertRaises(InvalidRequest):
                list_memories(self.anna, self.db, now=NOW, **options)

    def test_gone_memories_appear_nowhere(self):
        for memory_id in (self.remember("tea", status="revoked"), self.remember("tea", status="deleted"),
                          self.remember("tea", expires_at=NOW - timedelta(seconds=1))):
            with self.assertRaises(NotFound):
                get_memory(self.anna, self.db, memory_id, now=NOW)
        self.assertEqual((self.values(), search_memories(self.anna, self.db, "tea", now=NOW), self.export()["memories"]), ([], (), []))
        for status in ("revoked", "deleted", "everything", ""):
            with self.assertRaises(InvalidRequest):
                self.values(MemoryFilter(statuses=(status,)))
            with self.assertRaises(InvalidRequest):
                self.export(statuses=[status])

    def test_bad_filters_are_refused_without_repeating_them(self):
        for wanted in (MemoryFilter(kinds=("SECRET",)), MemoryFilter(statuses=()), MemoryFilter(text="SECRET" * 100), MemoryFilter(text="SECRET\x00"),
                       MemoryFilter(text="SECRET\ud83d"), MemoryFilter(tags=("SECRET\x00",)), MemoryFilter(tags=("SECRET\ud83d",)),
                       MemoryFilter(tags=("",)), MemoryFilter(spaces=("SECRET\x00",))):
            with self.assertRaises(InvalidRequest) as caught:
                self.values(wanted)
            self.assertNotIn("SECRET", str(caught.exception))

    def test_an_archived_memory_can_be_opened(self):
        for status in ("archived", "superseded"):
            self.assertEqual(get_memory(self.anna, self.db, self.remember(status, status=status), now=NOW)["value"], status)

    def test_one_memory_with_its_sources_and_history(self):
        memory_id = self.remember("tea", tags=["a"])
        add_evidence(self.db, memory_id, quote="I like tea")
        add_evidence(self.db, memory_id, quote="LEFTOVER", retention_state="expired")
        add_evidence(self.db, self.remember("other"), quote="other")
        for number, (space, kind) in enumerate(((SPACES[ANNA], "memory.created"), (SPACES[ANNA], "memory.edited"), (SPACES[BEN], "memory.edited"))):
            insert(self.db, "um_memory_events", space_id=str(space), event_type=kind, memory_id=memory_id, payload='{"n": 1}',
                   created_at=NOW + timedelta(seconds=number))
        memory = get_memory(self.anna, self.db, UUID(memory_id), now=NOW)
        self.assertEqual((memory["value"], memory["tags"], memory["evidence_count"], memory["category"]), ("tea", ["a"], 2, "work"))
        self.assertEqual(sorted(row["quote"] for row in get_evidence(self.anna, self.db, memory_id, now=NOW)), ["", "I like tea"])
        self.assertEqual([row["event_type"] for row in get_history(self.anna, self.db, memory_id, now=NOW)], ["memory.created", "memory.edited"])
        self.assertEqual(get_history(self.anna, self.db, memory_id, now=NOW)[0]["payload"], {"n": 1})


class ChangeTests(RecordsTests):
    def change(self, memory_id, changes, **options):
        return update_memory(self.anna, self.db, self.writer, memory_id, changes,
                             **{"expected_version": 1, "known_spaces": ("work", "drone_racing"), "now": NOW} | options)

    def embedding(self, memory_id):
        return self.db.query("SELECT embedding FROM um_memories WHERE id = %(id)s", {"id": memory_id})[0]["embedding"]

    def test_a_change_makes_a_new_version_and_drops_the_old_vector(self):
        memory_id = self.remember("tea")
        self.assertEqual(self.change(memory_id, {"tags": ["x"]})["tags"], ["x"])
        self.assertIsNotNone(self.embedding(memory_id))  # the text is the same
        changed = self.change(memory_id, {"value": "coffee"}, expected_version=2)
        self.assertEqual((changed["value"], changed["version"], self.embedding(memory_id)), ("coffee", 3, None))
        self.assertEqual(self.writer.calls, [("update", ANNA)] * 2)

    def test_moving_to_another_area_keeps_the_vector(self):
        memory_id = self.remember("tea")
        self.assertEqual(self.change(memory_id, {"category": "drone_racing"})["category"], "drone_racing")
        self.assertIsNotNone(self.embedding(memory_id))
        self.assertEqual(self.values(MemoryFilter(spaces=("drone_racing",))), ["tea"])

    def test_an_old_version_changes_nothing(self):
        memory_id = self.remember("tea", version=5)
        with self.assertRaises(RuntimeError):
            self.change(memory_id, {"value": "coffee"})
        self.assertEqual(self.values(), ["tea"])
        self.assertIsNotNone(self.embedding(memory_id))

    def test_only_allowed_fields_and_values(self):
        memory_id = self.remember("tea")
        for changes in (
            {}, {"space_id": str(SPACES[BEN])}, {"owner": "x"}, {"created_by": "x"}, {"sensitivity": "normal"}, {"data_class": 0},
            {"status": "active"}, {"verification_status": "user_confirmed"}, {"version": 9}, {"proposed_by_buddy": None}, {"scopes": []},
            {"value": ""}, {"value": " "}, {"value": 5}, {"value": "x" * 4001}, {"value": "a\x00b"}, {"value": "\ud83d"}, {"tags": ["\ud83d"]}, {"subject": "x" * 256}, {"kind": "SECRET"},
            {"kind": ["fact"]}, {"tags": "abc"}, {"tags": [""]}, {"tags": ["x" * 65]}, {"tags": ["x"] * 21}, {"category": "unknown"},
            {"category": ["work"]}, {"valid_from": "2027-01-01"}, {"valid_from": NOW.replace(tzinfo=None)},
            {"value": "fine", "role = 'lead', value": "x"},
        ):
            with self.subTest(changes=changes), self.assertRaises(InvalidRequest) as caught:
                self.change(memory_id, changes)
            self.assertNotIn("SECRET", str(caught.exception))
        for version in (0, "1", True, None):
            with self.assertRaises(InvalidRequest):
                self.change(memory_id, {"value": "x"}, expected_version=version)
        self.assertEqual(self.values(), ["tea"])

    def test_typing_in_a_memory(self):
        claim = {"kind": "fact", "subject": "user", "predicate": "likes", "value": "tea", "language": "en"}
        memory_id = create_memory(self.anna, self.writer, claim, tags=["x"])
        self.assertEqual(get_memory(self.anna, self.db, memory_id, now=NOW)["value"], "tea")
        self.assertEqual(self.writer.calls, [("create", claim, ["x"], ANNA)])
        for bad in ({**claim, "owner": "x"}, {**claim, "tags": ["x" * 100_000]}, {**claim, "tags": []}, {**claim, "claim_type": "explicit"}, {"value": "tea"}, {**claim, "language": "x" * 9}, {**claim, "language": 5}):
            with self.assertRaises(InvalidRequest):
                create_memory(self.anna, self.writer, bad)
        # In a team only the lead: it is active at once, and a member may only propose (Ahsan, 2026-12-30).
        with self.assertRaises(ScopeDenied):
            create_memory(resolve_org_space(CARL, RED, self.people), self.writer, claim)
        create_memory(resolve_org_space(ANNA, RED, self.people), self.writer, claim)
        self.assertEqual(len(self.writer.calls), 2)


class ExportTests(RecordsTests):
    def test_the_document_has_everything_the_contract_asks_for(self):
        job = str(uuid4())
        insert(self.db, "um_import_jobs", id=job, method="paste")
        memory_id = self.remember("Müsli \N{BOWL WITH SPOON}", tags=["food"], sensitivity="private_only", data_class=3)
        add_evidence(self.db, memory_id, import_job_id=job, provider="chatgpt", quote="QUOTE", source_timestamp=NOW)
        add_evidence(self.db, memory_id, import_job_id=job, provider="chatgpt")
        add_memory(self.db, SPACES[BEN], "foreign")
        document = self.export()
        self.assertEqual(document["scope"], {"type": "personal", "space_id": str(SPACES[ANNA])})
        self.assertEqual((document["export_version"], document["exported_by"], document["filters"]),
                         ("1.0", str(ANNA), {"status": ["active"], "kind": None}))
        [memory] = document["memories"]
        self.assertLessEqual({"id", "kind", "subject", "predicate", "value", "language", "status", "sensitivity", "verification_status",
                              "confidence", "valid_from", "valid_until", "observed_at", "version", "tags", "created_at", "updated_at",
                              "evidence", "source_attribution"}, memory.keys())
        self.assertEqual((memory["id"], memory["value"], memory["tags"], len(memory["evidence"])), (memory_id, "Müsli \N{BOWL WITH SPOON}", ["food"], 2))
        self.assertEqual(memory["source_attribution"], [{"provider": "chatgpt", "import_job_id": job, "method": "paste"}])
        written = json.dumps(document, ensure_ascii=False)
        self.assertNotIn("QUOTE", written)
        read = json.loads(written)["memories"]
        plain = json.dumps(read, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
        self.assertEqual(document["manifest"], {"count": 1, "content_sha256": hashlib.sha256(plain).hexdigest()})
        self.assertNotEqual(content_hash(read), content_hash([{**read[0], "value": "changed"}]))

    def test_filters_and_the_event(self):
        self.remember("one", kind="goal"), self.remember("two"), self.remember("three", status="archived")
        document = self.export(kinds=["goal", "goal"], statuses=["archived", "active"], include_evidence=False)
        self.assertEqual([memory["value"] for memory in document["memories"]], ["one"])
        self.assertNotIn("evidence", document["memories"][0])
        self.assertEqual(self.events, [("memory.exported", {"count": 1, "filters": {"status": ["active", "archived"], "kind": ["goal"]}})])

    def test_a_team_export(self):
        add_memory(self.db, RED_SPACE, "red"), self.remember("mine")
        document = self.export(resolve_org_space(CARL, RED, self.people))
        self.assertEqual((document["scope"]["org_id"], document["scope"]["type"]), (RED, "organization"))
        self.assertEqual([memory["value"] for memory in document["memories"]], ["red"])

    def test_too_many_memories_are_not_cut_off_silently(self):
        for number in range(3):
            self.remember(str(number))
        self.assertEqual(self.export(settings=MemorySettings(export_max_memories=3))["manifest"]["count"], 3)
        with self.assertRaises(ExportTooLarge):
            self.export(settings=MemorySettings(export_max_memories=2))
        self.assertEqual(len(self.events), 1)

    def test_the_event_and_the_export_belong_together(self):
        self.remember("tea")

        def fails(ctx, event_type, payload):
            insert(self.db, "um_memory_events", space_id=str(ctx.space_id), event_type=event_type, payload="{}", created_at=NOW)
            raise ConnectionError("down")

        with self.assertRaises(ConnectionError):
            build_export(self.anna, self.db, fails, now=NOW)
        self.assertEqual(self.db.query("SELECT id FROM um_memory_events", {}), [])

    def test_a_long_list_reads_the_sources_in_parts(self):
        from memory.records import export

        ids = [self.remember(str(number)) for number in range(7)]
        for memory_id in ids:
            add_evidence(self.db, memory_id)
        batch, export._EVIDENCE_BATCH = export._EVIDENCE_BATCH, 3
        self.addCleanup(setattr, export, "_EVIDENCE_BATCH", batch)
        self.assertEqual([len(memory["evidence"]) for memory in self.export()["memories"]], [1] * 7)


class DeletionTests(RecordsTests):
    def chunks(self, table="rt_history_chunks"):
        return sorted(row["text"] for row in self.db.query(f"SELECT text FROM {table}", {}))

    def quoted(self):
        """Which messages each candidate still quotes."""
        rows = self.db.query("SELECT id, evidence FROM um_memory_candidates", {})
        return {str(row["id"]): [item["message_id"] for item in from_json(row["evidence"])] for row in rows}

    def test_deleted_words_leave_the_candidates_too(self):
        """Without its source a candidate can only be rejected (Ahsan, 2026-12-30)."""
        one, two, other = add_candidate(self.db, (50, 500)), add_candidate(self.db, (50, 500), (50, 501)), add_candidate(self.db, (51, 500))
        forget_messages(self.db, "room", 50, [500])
        forget_chat(self.db, "room", 50)  # a room with the same number as Anna's own chat
        self.assertEqual(self.quoted(), {one: ["500"], two: ["500", "501"], other: ["500"]})
        forget_messages(self.db, "brain", 50, ["500"])
        self.assertEqual(self.quoted(), {one: [], two: ["501"], other: ["500"]})
        forget_chat(self.db, "brain", 50)
        self.assertEqual(self.quoted(), {one: [], two: [], other: ["500"]})

    def test_one_id_as_text_deletes_nothing(self):
        add_chunk(self.db, "rt_document_chunks", "file 3", document_id=3, owner_id=str(BEN))
        add_turn(self.db, "turn 5", 5)
        for call in (lambda: forget_documents(self.db, "35"), lambda: forget_messages(self.db, "brain", 50, "500"),
                     lambda: forget_account(self.db, ANNA, SPACES[ANNA], "50")):
            with self.assertRaises(ValueError):
                call()
        self.assertEqual((self.chunks("rt_document_chunks"), self.chunks()), (["file 3"], ["turn 5"]))

    def test_deleting_a_memory_leaves_the_chat_alone(self):
        """The memory, its vector and its quotes go; old chats stay as they are (Ahsan, 2026-12-30)."""
        memory_id, other = self.remember("tea"), self.remember("tea too")
        for owner in (memory_id, other):
            add_evidence(self.db, owner)
        add_turn(self.db, "I like tea", 500)
        applied, waiting = add_candidate(self.db, (50, 500), status="applied", memory_id=memory_id), add_candidate(self.db, (50, 500))
        delete_memory(self.anna, self.db, self.writer, memory_id, now=NOW)
        row = self.db.query("SELECT status, embedding FROM um_memories WHERE id = %(id)s", {"id": memory_id})[0]
        self.assertEqual(row, {"status": "revoked", "embedding": None})
        quotes = self.db.query("SELECT memory_id, quote, retention_state FROM um_source_evidence", {})
        self.assertEqual({str(row["memory_id"]): (row["quote"], row["retention_state"]) for row in quotes},
                         {memory_id: ("", "deleted"), other: ("QUOTE", "retained")})
        self.assertEqual((self.values(), self.chunks()), (["tea too"], ["I like tea"]))
        self.assertEqual(self.quoted(), {applied: [], waiting: ["500"]})
        self.assertEqual(self.writer.calls, [("revoke", ANNA)])
        with self.assertRaises(NotFound):
            delete_memory(self.anna, self.db, self.writer, memory_id, now=NOW)

    def test_a_failure_in_between_deletes_nothing(self):
        memory_id = self.remember("tea")
        add_evidence(self.db, memory_id)

        class Failing:
            query, atomic = self.db.query, self.db.atomic

            def execute(self, sql, params):
                raise ConnectionError("down")

        with self.assertRaises(ConnectionError):
            delete_memory(self.anna, Failing(), self.writer, memory_id, now=NOW)
        self.assertEqual(self.values(), ["tea"])

    def test_it_works_before_the_search_columns_exist(self):
        memory_id = self.remember("tea")
        for name in ("embedding", "search"):
            if self.db.kind == "postgres" or name == "search":
                self.db.execute(f"ALTER TABLE um_memories DROP COLUMN {name}", {})
        self.db.statements.clear()
        update_memory(self.anna, self.db, self.writer, memory_id, {"value": "coffee"}, expected_version=1, indexed=False, now=NOW)
        delete_memory(self.anna, self.db, self.writer, memory_id, indexed=False, now=NOW)
        self.assertEqual(self.values(), [])
        self.assertFalse([sql for sql in self.db.statements if "embedding" in sql])

    def test_deleted_messages_leave_the_index_with_their_summaries(self):
        add_turn(self.db, "turn 9", 9), add_turn(self.db, "turn 10", 10), add_turn(self.db, "turn 11", 11)
        add_turn(self.db, "summary 1 to 10", 1, 10), add_turn(self.db, "summary 11 to 20", 11, 20)
        add_turn(self.db, "other chat", 10, chat_id=51)
        add_turn(self.db, "room 10", 10, kind="room", owner=None, room=7)
        kept, gone = self.remember("a"), self.remember("b")
        add_evidence(self.db, kept, message_id="9"), add_evidence(self.db, gone, message_id="10")
        add_evidence(self.db, kept, message_id="10", provider="chatgpt")
        lost = forget_messages(self.db, "brain", 50, ["10", 10, "abc", None, "1; DROP TABLE x"])
        self.assertEqual(lost, (LostSummary("brain", 50, 1, 10),))
        self.assertEqual(self.chunks(), ["other chat", "room 10", "summary 11 to 20", "turn 11", "turn 9"])
        rows = self.db.query("SELECT message_id, provider, quote FROM um_source_evidence", {})
        self.assertEqual({(row["message_id"], row["provider"]): row["quote"] for row in rows},
                         {("9", "flobrain"): "QUOTE", ("10", "flobrain"): "", ("10", "chatgpt"): "QUOTE"})
        self.assertEqual(sorted(self.values()), ["a", "b"])  # an approved memory stays until the user deletes it
        add_evidence(self.db, kept, message_id="12")  # from Anna's own chat 50, not from room 50
        self.assertEqual(forget_messages(self.db, "room", 50, [10, 12]), ())
        self.assertNotIn("room 10", self.chunks())
        [row] = self.db.query("SELECT quote FROM um_source_evidence WHERE message_id = '12'", {})
        self.assertEqual(row["quote"], "QUOTE")
        with self.assertRaises(ValueError):
            forget_messages(self.db, "email", 50, [10])

    def test_a_deleted_chat_leaves_the_index(self):
        for chat_id, kind, owner in ((50, "brain", ANNA), (51, "brain", ANNA), (50, "room", None)):
            add_turn(self.db, f"{kind} {chat_id}", 1, chat_id=chat_id, kind=kind, owner=owner, room=None if owner else 7)
        memory_id = self.remember("a")
        for chat_id, provider in (("50", "flobrain"), ("51", "flobrain"), ("50", "claude")):
            add_evidence(self.db, memory_id, conversation_id=chat_id, provider=provider)
        forget_chat(self.db, "brain", 50)
        self.assertEqual(self.chunks(), ["brain 51", "room 50"])
        rows = self.db.query("SELECT conversation_id, provider, quote, retention_state FROM um_source_evidence", {})
        self.assertEqual([(row["provider"], row["conversation_id"], row["retention_state"]) for row in rows if not row["quote"]],
                         [("flobrain", "50", "deleted")])
        forget_chat(self.db, "room", 50)
        self.assertEqual(self.chunks(), ["brain 51"])
        with self.assertRaises(ValueError):
            forget_chat(self.db, "email", 50)

    def test_deleted_files_leave_the_index(self):
        for number in (1, 2, 3):
            add_chunk(self.db, "rt_document_chunks", f"file {number}", document_id=number, owner_id=str(ANNA))
        self.assertEqual((forget_documents(self.db, []), forget_documents(self.db, [1, 3])), (0, 2))
        self.assertEqual(self.chunks("rt_document_chunks"), ["file 2"])

    def test_a_deleted_account_leaves_nothing_personal_in_any_index(self):
        for person in (ANNA, BEN):
            add_memory(self.db, SPACES[person], "tea")
            add_turn(self.db, f"turn {person}", 1, owner=person)
            add_chunk(self.db, "rt_document_chunks", f"file {person}", document_id=1, owner_id=str(person))
        team = add_memory(self.db, RED_SPACE, "team tea")
        add_evidence(self.db, team, conversation_id="50"), add_evidence(self.db, team, conversation_id="60", quote="BEN SAID")
        add_evidence(self.db, self.db.query("SELECT id FROM um_memories WHERE space_id = %(s)s", {"s": str(SPACES[ANNA])})[0]["id"], provider="claude")
        add_turn(self.db, "room", 1, owner=None, kind="room", room=7)
        forget_account(self.db, ANNA, SPACES[ANNA], [50])
        self.assertEqual((self.chunks(), self.chunks("rt_document_chunks")), (["room", f"turn {BEN}"], [f"file {BEN}"]))
        left = self.db.query("SELECT space_id FROM um_memories WHERE embedding IS NOT NULL OR search IS NOT NULL", {})
        self.assertEqual({str(row["space_id"]) for row in left}, {str(SPACES[BEN]), str(RED_SPACE)})
        quotes = self.db.query("SELECT quote FROM um_source_evidence ORDER BY quote", {})
        self.assertEqual([row["quote"] for row in quotes], ["", "", "BEN SAID"])  # the team memory stays, without Anna's words
        self.assertEqual(self.values(), [])
        forget_account(self.db, BEN, None, [])
        self.assertEqual(self.chunks(), ["room"])

    def test_a_reader_other_than_the_user_cannot_use_the_users_screens(self):
        self.remember("tea")
        self.people.allow(ANNA)
        from memory.access.resolve import resolve_buddy

        buddy = resolve_buddy(ANNA, "tutor", self.people)
        self.assertEqual(list_memories(buddy, self.db, now=NOW).total, 0)
        with self.assertRaises(ScopeDenied):
            self.export(buddy)
        self.assertEqual(replace(self.anna, purpose="x").purpose, "x")


if __name__ == "__main__":
    unittest.main()
