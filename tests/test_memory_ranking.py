"""Ranking and the question set (memory pack R7 and R2), offline with a fake model.

Run from the repository root:
    python -m unittest discover -s tests -p "test_memory_ranking.py"
"""

import asyncio
import json
import re
import time
import unittest
from pathlib import Path

from memory.model import ModelUnavailable
from memory.ranking.question_set import KINDS, SearchRun, comparison_table, measure, parse_questions
from memory.ranking.rerank import RankItem, order
from memory.settings import MemorySettings
from memory.tokens import count_tokens, cut
from tests.memory_fakes import FakeExtractionClient as FakeModel

GOLDEN = Path(__file__).parent / "memory_golden"


def items(*texts, private=()):
    return [RankItem(f"k{i}", text, text not in private) for i, text in enumerate(texts)]


def scoring(rule):
    """A model that gives each item ``rule(text)``."""
    def respond(user):
        sent = json.loads(user)["items"]
        return {"scores": [{"ref": item["ref"], "score": rule(item["text"])} for item in reversed(sent)]}
    return FakeModel(respond)


def rank(model, found, question="Which one?", **settings):
    return asyncio.run(order(question, found, model, MemorySettings(**settings)))


def texts(ranking):
    return [item.text for item in ranking.items]


class RerankTests(unittest.TestCase):
    def test_best_first_with_scores_from_0_to_1(self):
        result = rank(scoring({"a": 0.1, "b": 1, "c": 0.5}.get), items("a", "b", "c"))
        self.assertEqual((texts(result), result.fallback), (["b", "c", "a"], None))
        self.assertEqual(result.scores, {"k0": 0.1, "k1": 1.0, "k2": 0.5})

    def test_equal_scores_keep_the_merge_order(self):
        self.assertEqual(texts(rank(scoring(lambda text: 0.5), items("c", "a", "b"))), ["c", "a", "b"])

    def test_only_the_top_is_sent_and_the_rest_stays_behind_it(self):
        model = scoring(lambda text: int(text) / 100)
        result = rank(model, items(*map(str, range(50))), rerank_top=40)
        self.assertEqual(len(json.loads(model.calls[0]["user"])["items"]), 40)
        self.assertEqual(texts(result), [str(i) for i in (*range(39, -1, -1), *range(40, 50))])

    def test_long_texts_are_cut(self):
        model = scoring(lambda text: 0.5)
        rank(model, items("word " * 5000, "b"), question="why " * 5000, rerank_text_tokens=300, rerank_question_tokens=50)
        sent = json.loads(model.calls[0]["user"])
        self.assertLessEqual(count_tokens(sent["items"][0]["text"]), 300)
        self.assertGreater(count_tokens(sent["items"][0]["text"]), 250)
        self.assertLessEqual(count_tokens(sent["question"]), 50)

    def test_private_text_is_never_sent_and_keeps_its_place(self):
        model = scoring({"a": 0.1, "b": 0.9, "c": 0.5}.get)
        result = rank(model, items("a", "SECRET", "b", "c", private=("SECRET",)))
        self.assertNotIn("SECRET", model.calls[0]["user"])
        self.assertEqual(texts(result), ["b", "SECRET", "c", "a"])
        self.assertNotIn("k1", result.scores)

    def test_secrets_never_go_to_the_model(self):
        model = scoring({"a": 0.1, "b": 0.9, "c": 0.5}.get)
        long = "word " * 5000 + "my password is hunter2-blue"  # found although it would be cut off
        result = rank(model, items("a", "the password is hunter2-blue", "b", long, "c"))
        self.assertNotIn("hunter2", model.calls[0]["user"])
        self.assertEqual([len(json.loads(model.calls[0]["user"])["items"]), result.scores.keys()], [3, {"k0", "k2", "k4"}])
        self.assertEqual((texts(result)[0], texts(result)[1], result.fallback), ("b", "the password is hunter2-blue", None))
        found = items("a", "b")
        for question in ("is my password hunter2-blue still valid?", "why " * 5000 + "my password is hunter2-blue"):
            silent = scoring(lambda text: 1)
            result = rank(silent, found, question=question)
            self.assertEqual((silent.calls, result.fallback, texts(result)), ([], "withheld", ["a", "b"]))
        self.assertEqual(rank(scoring(lambda text: 1), items("a", "my pin is 4471")).fallback, "nothing_to_rank")

    def test_nothing_to_rank_calls_no_model(self):
        model = scoring(lambda text: 1)
        for found in ([], items("a"), items("a", "S", private=("S",)), items("a", " ")):
            self.assertEqual(rank(model, found).items, tuple(found))
        self.assertEqual(rank(model, items("a", "b"), question=" ").fallback, "nothing_to_rank")
        self.assertEqual(model.calls, [])

    def test_any_failure_keeps_the_merge_order(self):
        good = [{"ref": 1, "score": 0.1}, {"ref": 2, "score": 0.9}]
        answers = {
            "unavailable": [ModelUnavailable("down"), RuntimeError("bug"), OSError("net")],
            "invalid_output": [
                ValueError("not json"), None, [], {}, {"scores": None}, {"scores": good[:1]}, {"scores": good, "x": 1},
                {"scores": [good[0], good[0]]}, {"scores": [good[0], {"ref": 3, "score": 1}]}, {"scores": [good[0], {"ref": True, "score": 1}]},
                {"scores": [good[0], {"ref": 2, "score": 1.1}]}, {"scores": [good[0], {"ref": 2, "score": 10**400}]}, {"scores": [good[0], {"ref": 2, "score": float("nan")}]},
                {"scores": [good[0], {"ref": 2, "score": "1"}]}, {"scores": [good[0], {"ref": 2}]}, {"scores": [good[0], 5]},
            ],
        }
        for reason, cases in answers.items():
            for answer in cases:
                with self.subTest(answer=repr(answer)), self.assertLogs("memory", "WARNING"):
                    result = rank(FakeModel(lambda user, answer=answer: answer), items("a", "b"))
                    self.assertEqual((texts(result), result.scores, result.fallback), (["a", "b"], {}, reason))

    def test_a_slow_model_is_given_up_on(self):
        class Slow:
            async def complete_json(self, **_):
                await asyncio.sleep(30)

        start = time.monotonic()
        with self.assertLogs("memory", "WARNING"):
            result = rank(Slow(), items("a", "b"), rerank_timeout_ms=50)
        self.assertLess(time.monotonic() - start, 0.9)
        self.assertEqual((texts(result), result.fallback), (["a", "b"], "timeout"))

    def test_logs_hold_no_text(self):
        model = FakeModel(lambda user: ModelUnavailable(user))
        with self.assertLogs("memory", "WARNING") as logs:
            rank(model, items("SEEDED-A", "SEEDED-B"), question="SEEDED-Q")
        self.assertNotIn("SEEDED", " ".join(logs.output))

    def test_repeated_keys_are_refused(self):
        with self.assertRaises(ValueError):
            rank(scoring(lambda text: 1), [RankItem("k", "a", True), RankItem("k", "b", True)])

    def test_cut(self):
        self.assertEqual((cut("", 5), cut("short", 50)), ("", "short"))


class QuestionSetTests(unittest.TestCase):
    def setUp(self):
        self.questions = parse_questions((GOLDEN / "questions.jsonl").read_text(encoding="utf-8").splitlines())
        rows = [json.loads(line) for line in (GOLDEN / "search_corpus.jsonl").read_text(encoding="utf-8").splitlines()]
        self.corpus = {(row["index"], row["ref"]): row["text"] for row in rows}

    async def keyword_search(self, question):
        """A deliberately plain search: shared words. A stand-in, not FloBrain's search."""
        def words(text):
            return set(re.findall(r"\w+", text.lower()))
        score = {ref: len(words(question.text) & words(text)) for ref, text in self.corpus.items()}
        return SearchRun(tuple(sorted((ref for ref in score if score[ref]), key=lambda ref: -score[ref])))

    def reranked(self, model):
        async def search(question):
            refs = (await self.keyword_search(question)).refs
            result = await order(question.text, [RankItem(":".join(ref), self.corpus[ref], True) for ref in refs], model, MemorySettings())
            by_key = {":".join(ref): ref for ref in refs}
            return SearchRun(tuple(by_key[item.key] for item in result.items), tokens=100, cost=0.001)
        return search

    def test_the_set_is_complete(self):
        self.assertTrue(30 <= len(self.questions) <= 50)
        for kind in KINDS:
            self.assertGreaterEqual(sum(q.kind == kind for q in self.questions), 5, kind)
        self.assertLessEqual({ref for q in self.questions for ref in q.expected}, set(self.corpus))
        self.assertTrue(all(len(q.expected) > 1 for q in self.questions if q.kind == "multi-part"))

    def test_bad_lines_are_reported_with_their_number(self):
        good = {"id": "q1", "question": "?", "scope": {"reader": "main_chat", "user": "u"}, "expected": [{"index": "memories", "ref": "m"}], "kind": "exact"}
        self.assertEqual(len(parse_questions([json.dumps(good), ""])), 1)
        for change in ({"kind": "easy"}, {"expected": []}, {"expected": [{"index": "web", "ref": "m"}]}, {"question": ""}, {"extra": 1},
                       {"scope": {"reader": "admin", "user": "u"}}, {"scope": None}, {"id": 5}):
            with self.subTest(change), self.assertRaisesRegex(ValueError, "line 2"):
                parse_questions(["", json.dumps({**good, **change})])
        with self.assertRaisesRegex(ValueError, "line 2.*repeated"):
            parse_questions([json.dumps(good)] * 2)

    def test_the_numbers_are_right(self):
        chosen = self.questions[:4]
        wanted = [next(iter(q.expected)) for q in chosen]
        filler = [("memories", f"x{i}") for i in range(20)]
        answers = iter([
            SearchRun((wanted[0],), 10, 0.5),                       # first
            SearchRun((filler[0], filler[0], wanted[1])),           # second, a repeated result counts once
            SearchRun((*filler[:7], wanted[2])),                    # eighth
            SearchRun(tuple(filler)),                               # missed
        ])
        ticks = iter([0, 0.1, 1, 1.2, 2, 2.3, 3, 4.0])

        async def search(question):
            return next(answers)

        report = asyncio.run(measure("x", search, chosen, clock=lambda: next(ticks)))
        self.assertEqual((report.recall_at_5, report.recall_at_10, report.missed), (0.5, 0.75, 1))
        self.assertAlmostEqual(report.first_hit_rank, (1 + 2 + 8) / 3)
        self.assertAlmostEqual(report.mean_reciprocal_rank, (1 + 1 / 2 + 1 / 8) / 4)
        self.assertAlmostEqual(report.median_ms, 250)
        self.assertAlmostEqual(report.p95_ms, 1000)
        self.assertEqual((report.tokens, report.cost), (10, 0.5))

    def test_reranking_shows_up_in_the_table(self):
        """With a model that knows the answers. It proves the wiring, not real quality."""
        answers = {q.text: {self.corpus[ref] for ref in q.expected} for q in self.questions}

        def respond(user):
            sent = json.loads(user)
            return {"scores": [{"ref": i["ref"], "score": float(i["text"] in answers[sent["question"]])} for i in sent["items"]]}

        async def run_all():
            return [await measure("shared words (stand-in)", self.keyword_search, self.questions),
                    await measure("plus rerank", self.reranked(FakeModel(respond)), self.questions),
                    await measure("rerank down", self.reranked(FakeModel(lambda user: ModelUnavailable("down"))), self.questions)]

        with self.assertLogs("memory", "WARNING"):
            plain, better, down = asyncio.run(run_all())
        print("\n" + comparison_table([plain, better, down]))
        self.assertGreater(better.mean_reciprocal_rank, plain.mean_reciprocal_rank)
        self.assertGreaterEqual(better.recall_at_5, plain.recall_at_5)
        self.assertEqual((down.mean_reciprocal_rank, down.recall_at_5), (plain.mean_reciprocal_rank, plain.recall_at_5))


if __name__ == "__main__":
    unittest.main()
