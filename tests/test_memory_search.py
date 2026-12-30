"""Search by meaning and keywords, and its index (seat M2: R4 and R5). Invented data, no model.

Run from the repository root:
    python -m unittest discover -s tests -p "test_memory_search.py"
See tests/memory_store.py for running the same tests on Postgres.
"""

import asyncio
import json
import time
import unittest
from datetime import timedelta
from pathlib import Path
from uuid import UUID

from memory.access.context import ConsentRequired, ScopeDenied
from memory.access.resolve import resolve_buddy, resolve_org_space, resolve_personal_space
from memory.ranking.question_set import SearchRun, measure, parse_questions
from memory.ranking.rerank import order
from memory.search.hybrid import (
    KEYWORD, VECTOR, Hit, HybridSearch, SearchPlan, access, keyword_text, rank_items, rrf, vector_literal,
)
from memory.search.indexing import fill_embeddings
from memory.settings import MemorySettings
from tests.memory_fakes import FakeExtractionClient
from tests.memory_store import (
    ANNA, BEN, DORA, NOW, RED, RED_SPACE, SPACES, FakeDirectory, add_chunk, add_evidence, add_knowledge, add_memory, add_turn,
    embed, literal, open_database,
)

MEMORIES = ("memories",)


class SearchTests(unittest.TestCase):
    def setUp(self):
        self.db, self.people = open_database(), FakeDirectory()
        self.addCleanup(self.db.close)
        self.anna = resolve_personal_space(ANNA, self.people)

    def remember(self, value, **changes):
        return add_memory(self.db, SPACES[ANNA], value, **changes)

    def run_search(self, *queries, ctx=None, indexes=MEMORIES, embedder=embed, **settings):
        search = HybridSearch(self.db, embedder, MemorySettings(**settings))
        plan = SearchPlan(indexes, queries)
        result = search.run(plan, ctx or self.anna, now=NOW)
        return result, search.load(search.merge(result), plan, ctx or self.anna, now=NOW)

    def test_an_exact_code_and_a_paraphrase_are_both_found(self):
        code = self.remember("Ticket E-4471 waits for Lena")
        meaning = self.remember("My automobile needs repair")
        for number in range(30):
            self.remember(f"Lunch plan number {number} with rice")
        result, found = self.run_search("What is the state of E-4471?")
        self.assertEqual(found[0].row_id, code)
        self.assertEqual([hit.row_id for hit in result.lists[1]], [code])  # by keyword, although the other words differ
        result, found = self.run_search("car broken")
        self.assertEqual((found[0].row_id, result.lists[1]), (meaning, ()))  # no word in common: only by meaning

    def test_every_hit_says_where_it_comes_from(self):
        first = self.remember("likes green tea")
        add_knowledge(self.db, "green tea is in the kitchen")
        result, found = self.run_search("green tea", "tea", indexes=("memories", "knowledge"))
        self.assertEqual(len(result.lists), 8)  # two queries, two indexes, two searches
        for hits in result.lists:
            self.assertEqual([hit.rank for hit in hits], [1])
        hit = result.lists[0][0]
        self.assertEqual((hit.key, hit.index, hit.query, hit.kind, hit.row_id), (f"memories:{first}", "memories", "green tea", VECTOR, first))
        self.assertEqual({(h.query, h.kind) for hits in result.lists[:4] for h in hits},
                         {("green tea", VECTOR), ("green tea", KEYWORD), ("tea", VECTOR), ("tea", KEYWORD)})
        self.assertAlmostEqual(result.lists[0][0].score, 0.63, delta=0.15)
        self.assertEqual({item.index for item in found}, {"memories", "knowledge"})
        self.assertEqual(next(item for item in found if item.index == "knowledge").source,
                         {"file_path": "a.md", "heading_path": "A", "stale": False})

    def test_better_matches_come_first(self):
        far, near = self.remember("tea and cake and plates and cups and spoons"), self.remember("green tea")
        result, found = self.run_search("green tea")
        self.assertEqual([hit.row_id for hit in result.lists[0]], [near, far])
        self.assertGreater(result.lists[0][0].score, result.lists[0][1].score)
        self.assertEqual([item.row_id for item in found], [near, far])

    def test_better_keyword_matches_come_first_too(self):
        weak = self.remember("tea and cake and plates", id=str(UUID(int=1)))
        strong = self.remember("tea, more tea and even more tea", id=str(UUID(int=2)))
        self.assertEqual([hit.row_id for hit in self.run_search("tea", search_k=1)[0].lists[1]], [strong])
        self.assertEqual([hit.row_id for hit in self.run_search("tea")[0].lists[1]], [strong, weak])

    def test_the_limit_is_applied_after_the_filter(self):
        """Rows of others may never push out the caller's own."""
        for number in range(60):
            add_memory(self.db, SPACES[BEN], f"green tea {number}")
        mine = self.remember("green tea with many other words that make it a weaker match")
        result, found = self.run_search("green tea", search_k=5)
        self.assertEqual([[hit.row_id for hit in hits] for hits in result.lists], [[mine], [mine]])
        for number in range(8):
            self.remember(f"tea {number}")
        self.assertEqual([len(hits) for hits in self.run_search("tea", search_k=5)[0].lists], [5, 5])

    def test_the_vector_index_does_not_hide_the_callers_rows(self):
        if self.db.kind != "postgres":
            self.skipTest("needs Postgres with pgvector: set MEMORY_TEST_DATABASE_URL")
        for number in range(200):
            add_memory(self.db, SPACES[BEN], f"green tea {number}")  # all nearer than Anna's, and all different
        mine = self.remember("green tea and coffee and juice and bread and rice")
        for name in ("seqscan", "bitmapscan", "sort"):  # so that the vector index is used, as in a large table
            self.db.execute(f"SET LOCAL enable_{name} = off", {})
        plan = " ".join(str(row) for row in self.db.query(
            "EXPLAIN SELECT id FROM um_memories WHERE status = 'active' ORDER BY embedding <=> %(v)s::vector LIMIT 5", {"v": literal("tea")}))
        self.assertIn("embedding_idx", plan)
        self.assertEqual([hit.row_id for hit in self.run_search("green tea")[0].lists[0]], [mine])
        sent = next(sql for sql in self.db.statements if "ORDER BY (embedding" in sql)
        params = {**access("memories", self.anna, SearchPlan((), ()), NOW).params, "vector": literal("tea"), "limit": 5}
        self.assertNotIn("embedding_idx", str(self.db.query(f"EXPLAIN {sent}", params)))

    def test_every_statement_filters_in_the_database(self):
        self.remember("green tea")
        self.db.statements.clear()
        self.run_search("tea", indexes=("memories", "knowledge", "history", "documents"))
        *reads, evidence = self.db.statements
        self.assertEqual(len(reads), 9)  # two per index, and one to load the memory that was found
        self.assertIn("FROM um_source_evidence WHERE memory_id IN", evidence)  # of the memory that was loaded
        for sql in reads:
            self.assertRegex(sql, r"WHERE (space_id|data_class|chat_kind|owner_id) ")

    def test_expired_and_inactive_memories_are_not_found(self):
        self.remember("tea old", expires_at=NOW - timedelta(seconds=1))
        kept = self.remember("tea soon", expires_at=NOW + timedelta(days=1))
        for status in ("superseded", "archived", "revoked", "deleted"):
            self.remember(f"tea {status}", status=status)
        self.assertEqual([item.row_id for item in self.run_search("tea")[1]], [kept])

    def test_without_an_embedding_keywords_still_work(self):
        kept = self.remember("green tea")

        def broken(texts):
            raise RuntimeError("SECRET QUESTION")

        for embedder in (broken, lambda texts: [[0.1] * 3 for _ in texts], lambda texts: [], lambda texts: [[float("nan")] * 384],
                         lambda texts: None):
            with self.subTest(embedder=embedder), self.assertLogs("memory.search.hybrid", "WARNING") as logs:
                result, found = self.run_search("tea", embedder=embedder)
            self.assertEqual((result.fallback, [item.row_id for item in found]), ("keyword_only", [kept]))
            self.assertNotIn("SECRET", "".join(logs.output))
        self.assertIsNone(self.run_search("tea")[0].fallback)

    def test_a_database_failure_is_not_an_empty_answer(self):
        class Down:
            atomic = self.db.atomic

            def query(self, sql, params):
                raise ConnectionError("down")

        with self.assertRaises(ConnectionError):
            HybridSearch(Down(), embed, MemorySettings()).run(SearchPlan(MEMORIES, ("tea",)), self.anna, now=NOW)

    def test_an_ordinary_question_is_found_by_its_words(self):
        """Not every word of a question is in the memory. Without vectors nothing else could find it."""
        self.remember("Lunch with Lena"), self.remember("The rent rises next year")
        kept = self.remember("The rent is 950 euros since May")

        def broken(texts):
            raise RuntimeError

        with self.assertLogs("memory.search.hybrid", "WARNING"):
            result, found = self.run_search("How much is my rent now since May?", embedder=broken)
        self.assertEqual((result.fallback, found[0].row_id, len(found)), ("keyword_only", kept, 2))

    def test_old_turns_of_one_chat_only(self):
        for number in range(60):
            add_turn(self.db, "green tea", number, chat_id=51)
        add_turn(self.db, "tea and cake and plates", 500)
        add_turn(self.db, "tea of ben", 501, owner=BEN)
        search = HybridSearch(self.db, embed, MemorySettings())
        for chat_id, expected in ((50, ["tea and cake and plates"]), (51, ["green tea"] * 40), (52, [])):
            plan = SearchPlan(("history",), ("green tea",), chat_id=chat_id)
            found = search.load(search.merge(search.run(plan, self.anna, now=NOW)), plan, self.anna, now=NOW)
            self.assertEqual([item.text for item in found], expected)

    def test_named_files_only(self):
        self.people.allow(ANNA, ceiling=0)  # handing over a file is the permission, whatever the ceiling (Ahsan, 2026-12-30)
        for number, owner in ((1, ANNA), (2, ANNA), (3, BEN)):
            add_chunk(self.db, "rt_document_chunks", f"tea file {number}", document_id=number, owner_id=str(owner))
        search = HybridSearch(self.db, embed, MemorySettings())
        buddy, odd = resolve_buddy(ANNA, "tutor", self.people), ("abc", UUID(int=1), "9" * 30, None, -1, 2**70)
        for ctx, files, expected in (
            (self.anna, (), {1, 2}), (self.anna, (1, 3), {1}), (self.anna, odd, set()),
            (buddy, (), set()), (buddy, (1, 3), {1}), (buddy, ("2", *odd), {2}), (buddy, odd, set()),
        ):
            with self.subTest(reader=ctx.reader, files=files):
                plan = SearchPlan(("documents",), ("tea",), files=files)
                found = search.load(search.merge(search.run(plan, ctx, now=NOW)), plan, ctx, now=NOW)
                self.assertEqual({item.source["document_id"] for item in found}, expected)
        with self.assertRaises(ValueError):  # one id as text would mean files 1 and 2
            search.run(SearchPlan(("documents",), ("tea",), files="12"), buddy, now=NOW)

    def test_a_found_memory_says_where_it_comes_from(self):
        memory_id = self.remember("tea")
        self.people.allow(ANNA)
        evidence = add_evidence(self.db, memory_id, quote="SECRET QUOTE")
        full = {"id": evidence, "provider": "flobrain", "conversation_id": "50", "message_id": "500"}
        for ctx, expected in ((self.anna, full), (resolve_buddy(ANNA, "tutor", self.people), {"id": evidence})):
            [found] = self.run_search("tea", ctx=ctx)[1]
            self.assertEqual(found.source["evidence"], [expected])
            self.assertNotIn("SECRET", str(found))

    def test_only_as_many_as_the_reranker_reads(self):
        for number in range(30):
            self.remember(f"tea {number}")
        self.assertEqual(len(self.run_search("tea", rerank_top=7)[1]), 7)

    def test_odd_questions(self):
        self.remember("green tea")
        for queries in ((), ("",), ("   ",)):
            result, found = self.run_search(*queries)
            self.assertEqual((result.lists, result.fallback, found), ((), None, []))
        for query in ("?!", "\"\"", "-", "OR", "'", "\\", "%", "a:*b & !c | (d", "日本語", "\N{TEACUP WITHOUT HANDLE}",
                      "a" * 3000, "green\x00tea", "tea \ud83d", "green tea " * 20_000, "tea a1b2" + "c3" * 2000, "100% %s %(x)s"):
            with self.subTest(query=query):
                self.run_search(query)
        self.assertEqual(len(self.run_search("tea", " tea ", "tea")[0].lists), 2)  # the same question once
        self.assertEqual(len(self.run_search(*map(str, range(9)), search_max_queries=5)[0].lists), 10)
        with self.assertRaises(ValueError):
            self.run_search("tea", indexes=("um_memories; DROP TABLE um_memories",))

    def test_rights_come_before_anything_else(self):
        self.people.teams[RED] = type(self.people.teams[RED])(RED_SPACE, {"intern": ["memory:read"]})
        asked = []
        with self.assertRaises(ScopeDenied):
            self.run_search("tea", ctx=resolve_org_space(DORA, RED, self.people), embedder=asked.append)
        with self.assertRaises(ConsentRequired):
            self.run_search("tea", ctx=resolve_buddy(ANNA, "tutor", self.people), embedder=asked.append)
        self.assertEqual(asked, [])

    def test_private_and_regulated_text_does_not_go_to_the_reranker(self):
        """M2 finds, M4 ranks."""
        self.remember("tea open"), self.remember("tea PRIVATE", sensitivity="private_only"), self.remember("tea third")
        _, found = self.run_search("tea")
        self.assertEqual({item.text.split()[-1]: item.may_leave for item in found}, {"open": True, "PRIVATE": False, "third": True})

        def score(user):
            return {"scores": [{"ref": item["ref"], "score": float("third" in item["text"])} for item in json.loads(user)["items"]]}

        model = FakeExtractionClient(score)
        ranking = asyncio.run(order("tea", rank_items(found), model, MemorySettings()))
        self.assertIsNone(ranking.fallback)
        self.assertNotIn("PRIVATE", model.calls[0]["user"])
        self.assertEqual({item.key for item in ranking.items}, {item.key for item in found})
        shown = [item.text.split()[-1] for item in ranking.items if item.may_leave]
        self.assertEqual(shown, ["third", "open"])


class MergeTests(unittest.TestCase):
    def test_every_place_adds_its_share(self):
        def hits(kind, *names):
            return [Hit(name, "memories", "q", kind, rank, 0.5, name) for rank, name in enumerate(names, 1)]

        merged = rrf([hits(VECTOR, "a", "b", "c"), hits(KEYWORD, "b", "d"), hits(VECTOR, "e")], 60)
        self.assertEqual([item.key for item in merged], ["b", "a", "e", "d", "c"])  # a and e are equal: by key
        self.assertAlmostEqual(merged[0].score, 1 / 62 + 1 / 61)
        self.assertEqual([(hit.kind, hit.rank) for hit in merged[0].trail], [(VECTOR, 2), (KEYWORD, 1)])
        self.assertEqual(rrf([], 60), [])

    def test_words_for_the_keyword_search(self):
        for query, expected in (
            ("What did Lena say?", "What OR did OR Lena OR say"),
            ("Where is E-4471?", '"E-4471"'),
            ("ticket INC0012345 or CS50x", '"INC0012345" OR "CS50x"'),
            ('he said "never on Monday" again', '"never on Monday"'),
            ("er sagte \u201enie am Montag\u201c", '"nie am Montag"'),
            ("server 10.0.0.7 (port 8443)", '"10.0.0.7"'),
            ("order 100245", '"100245"'),
            ("meeting at 3pm on the 2nd, 15 kg, 40%, $25, 12:30", "meeting OR at OR 3pm OR on OR the OR 2nd OR 15 OR kg OR 40% OR $25 OR 12:30"),
            ("plans for 2027", "plans OR for OR 2027"),
            ("cats -dogs --birds", "cats OR dogs OR birds"), ("tea or coffee OR", "tea OR coffee"),
            ('open "quote', "open OR quote"),
            ("", ""), ("?!", ""), ('""', ""), ("tea " + "x1" * 200, "tea"),
        ):
            with self.subTest(query=query):
                self.assertEqual(keyword_text(query), expected)
        self.assertEqual(keyword_text(" ".join(f"A{n}-{n}" for n in range(50))).count(" OR "), 9)
        self.assertEqual(keyword_text("tea " * 500).count("tea"), 50)

    def test_a_long_question_takes_no_time(self):
        for text in ("a1-" * 40_000, '"' * 120_000, "\u201c" * 120_000, "1" * 120_000, "1.1" * 40_000, "x " * 60_000, "-" * 120_000):
            start = time.perf_counter()
            keyword_text(text)
            self.assertLess(time.perf_counter() - start, 1, text[:5])

    def test_only_usable_vectors(self):
        self.assertTrue(vector_literal([0.5] * 384).startswith("[0.5,0.5"))
        for vector in ([0.5] * 383, [float("inf")] * 384, []):
            with self.assertRaises(ValueError):
                vector_literal(vector)


class QuestionSetTests(unittest.TestCase):
    """The 35 labelled questions on the real search. Only the embedding model is a stand-in."""

    def recall(self, embedder):
        golden = Path(__file__).parent / "memory_golden"
        db, people = open_database(), FakeDirectory()
        self.addCleanup(db.close)
        anna, refs = resolve_personal_space(ANNA, people), {}
        for number, row in enumerate(map(json.loads, (golden / "search_corpus.jsonl").read_text(encoding="utf-8").splitlines())):
            add_turn(db, row["text"], number)
            refs[number] = (row["index"], row["ref"])
        hybrid = HybridSearch(db, embedder, MemorySettings())

        async def search(question):
            plan = SearchPlan(("history",), (question.text,))
            found = hybrid.load(hybrid.merge(hybrid.run(plan, anna, now=NOW)), plan, anna, now=NOW)
            return SearchRun(tuple(refs[item.source["first_message_id"]] for item in found))

        questions = parse_questions((golden / "questions.jsonl").read_text(encoding="utf-8").splitlines())
        report = asyncio.run(measure("real search", search, questions))
        print(f"\n{db.kind}, {len(questions)} questions: recall@5 {report.recall_at_5:.2f}, recall@10 {report.recall_at_10:.2f}")
        return report

    def test_both_searches_together(self):
        self.assertGreater(self.recall(embed).recall_at_5, 0.55)  # 0.64 on SQLite, 0.79 on Postgres

    def test_keywords_alone(self):
        def broken(texts):
            raise RuntimeError

        with self.assertLogs("memory.search.hybrid", "WARNING"):
            self.assertGreater(self.recall(broken).recall_at_5, 0.55)  # 0.60 on SQLite, 0.74 on Postgres


class IndexTests(unittest.TestCase):
    def setUp(self):
        self.db = open_database()
        self.addCleanup(self.db.close)

    def vectors(self):
        return {str(row["id"]): row["embedding"] for row in self.db.query("SELECT id, embedding FROM um_memories", {})}

    def add(self, value, **changes):
        return add_memory(self.db, SPACES[ANNA], value, indexed=False, **changes)

    def test_a_worker_fills_what_is_missing(self):
        new = [self.add(f"tea {number}") for number in range(5)]
        gone = [self.add(f"tea {status}", status=status) for status in ("revoked", "superseded", "archived")]
        settings = MemorySettings(index_batch=2)
        self.assertEqual([fill_embeddings(self.db, embed, settings) for _ in range(2)], [5, 0])
        vectors = self.vectors()
        self.assertTrue(all(vectors[key] for key in new))
        self.assertFalse(any(vectors[key] for key in gone))

    def test_the_vector_is_made_of_the_whole_claim(self):
        seen = []
        self.add("Python", subject="Anna", predicate="prefers")
        fill_embeddings(self.db, lambda texts: seen.extend(texts) or embed(texts), MemorySettings())
        self.assertEqual(seen, ["Anna prefers Python"])

    def test_a_memory_changed_meanwhile_gets_the_vector_of_its_new_text(self):
        edited, revoked, same = self.add("tea a"), self.add("tea b"), self.add("tea c")
        asked = []

        def slow(texts):
            asked.append(texts)
            if len(asked) > 1:
                return embed(texts)
            self.db.execute("UPDATE um_memories SET value = 'coffee', version = 2 WHERE id = %(id)s", {"id": edited})
            self.db.execute("UPDATE um_memories SET status = 'revoked' WHERE id = %(id)s", {"id": revoked})
            return embed(texts)

        self.assertEqual(fill_embeddings(self.db, slow, MemorySettings()), 2)
        self.assertEqual(asked[1:], [["user says coffee"]])
        vectors = self.vectors()
        self.assertEqual((vectors[edited] is None, vectors[revoked], vectors[same] is None), (False, None, False))

    def test_one_bad_text_does_not_stop_the_others(self):
        bad = self.add("BAD tea", days=-5)  # the oldest: it is always first in the queue
        good = [self.add(f"tea {number}") for number in range(6)]

        def refuses(texts):
            if any("BAD" in text for text in texts):
                raise ValueError("SECRET")
            return embed(texts)

        def broken_number(texts):
            return [[float("nan")] * 384 if "BAD" in text else vector for text, vector in zip(texts, embed(texts))]

        for model in (refuses, broken_number):
            self.db.execute("UPDATE um_memories SET embedding = NULL", {})
            with self.assertLogs("memory.search.indexing", "WARNING") as logs:
                self.assertEqual(fill_embeddings(self.db, model, MemorySettings(index_batch=2)), 6)
            self.assertIn(bad, "".join(logs.output))
            self.assertNotIn("SECRET", "".join(logs.output))
            vectors = self.vectors()
            self.assertEqual((vectors[bad], all(vectors[key] for key in good)), (None, True))

    def test_a_failure_writes_nothing(self):
        self.add("tea")
        for broken in (lambda texts: [], lambda texts: [[1.0]] * len(texts), lambda texts: 1 / 0):
            with self.assertRaises((ValueError, ZeroDivisionError)):
                fill_embeddings(self.db, broken, MemorySettings())
        self.assertEqual(list(self.vectors().values()), [None])
        self.assertTrue(literal("x"))


if __name__ == "__main__":
    unittest.main()
