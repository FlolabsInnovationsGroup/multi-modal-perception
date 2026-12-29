"""Capture from chat, and compression (memory pack R11), offline with a fake model and store.

Run from the repository root:
    python -m unittest discover -s tests -p "test_memory_capture.py"
"""

import asyncio
import itertools
import logging
import re
import time
import unittest
from dataclasses import replace
from unittest import mock

from memory.capture.chat import CaptureSwitch, capture_message, skip_reason
from memory.capture.compression import CLAIM_STRENGTH, is_thin, merge_candidates
from memory.capture.measure import DetailCase, measure_detail
from memory.capture.originals import SourceRef, open_originals
from memory.extraction.schema import CLAIM_TYPES
from memory.extraction.service import ExtractionService
from memory.extraction.spaces import STARTER_SPACES, Space
from memory.extraction.types import (
    CandidateDraft,
    EvidenceDraft,
    ExtractionNotAllowed,
    ExtractionPolicy,
    ExtractionRejected,
    ExtractionUnavailable,
    NormalizedMessage,
)
from memory.extraction.validation import dedup_key
from memory.model import ModelUnavailable
from memory.settings import MemorySettings
from memory.tokens import count_tokens
from tests.memory_fakes import FakeExtractionClient, answering, candidate, document

ON = CaptureSwitch(enabled=True)
POLICY = ExtractionPolicy(allow_external_extraction=True, require_review=False)
FACT = "I moved to Lisbon in March."


def msg(message_id, text, role="user"):
    return NormalizedMessage(message_id, role, text)


def capture(client, text=FACT, context=(), *, switch=ON, policy=POLICY, role="user", spaces=None, **settings):
    values = MemorySettings(**settings)
    return asyncio.run(capture_message(
        "chat-1", msg("new", text, role), context, switch, policy, ExtractionService(client, values), spaces, values,
    ))


def quoting(*quotes):
    """A model that returns one candidate per quote, cited from the record that holds it."""
    def respond(user):
        records = re.findall(r'<record id="r1" message="(\w+)" role="\w+">\n(.*?)\n</record>', user, re.DOTALL)
        return document(user, *(
            candidate(quote, message_id=ref) for quote in quotes for ref, text in records if quote in text
        ))
    return FakeExtractionClient(respond)


class SecretTests(unittest.TestCase):
    def test_a_message_with_a_secret_is_never_captured(self):
        for text in ("my password is hunter2-blue", "the key is sk-proj-abcdefghij0123456789", "card 4111 1111 1111 1111 please"):
            with self.subTest(text):
                client = answering(candidate(text))
                self.assertEqual((capture(client, text).skipped, client.calls), ("secret", []))

    def test_a_secret_in_the_context_is_left_out(self):
        client = answering()
        capture(client, context=[msg("a", "my password is hunter2-blue"), msg("b", "I like the sea")])
        self.assertNotIn("hunter2", client.calls[0]["user"])
        self.assertIn("I like the sea", client.calls[0]["user"])

    def test_health_details_need_the_users_consent(self):
        text, context = "I was diagnosed with asthma last year", [msg("a", "My wife had a miscarriage"), msg("b", "I like the sea")]
        client = answering()
        self.assertEqual((capture(client, text, context).skipped, client.calls), ("health_without_consent", []))
        capture(client, "I moved to Lisbon in March.", context)
        self.assertNotIn("miscarriage", client.calls[0]["user"])
        self.assertIn("I like the sea", client.calls[0]["user"])
        agreed = answering()
        self.assertIsNone(capture(agreed, text, context, switch=CaptureSwitch(True, health_consent=True)).skipped)
        self.assertIn("miscarriage", agreed.calls[0]["user"])


class SlowStoreTests(unittest.TestCase):
    def test_a_store_that_hangs_is_reported(self):
        class Hanging:
            async def load_messages(self, refs):
                await asyncio.sleep(30)

        item = EvidenceDraft("c", "m", 0, 3, "tea", "flobrain", "c")
        with self.assertLogs("memory", "WARNING"):
            start = time.monotonic()
            result = asyncio.run(open_originals([item], Hanging(), MemorySettings(store_timeout_ms=50)))
        self.assertLess(time.monotonic() - start, 1.5)
        self.assertEqual([entry.reason for entry in result.not_opened], ["unavailable"])


class SwitchTests(unittest.TestCase):
    def test_native_capture_on_and_off(self):
        client = answering(candidate("I moved to Lisbon", predicate="lives_in", value="Lisbon"))
        result = capture(client)
        found = result.candidates[0]
        source = found.evidence[0]
        self.assertEqual((result.import_method, result.chat_id, result.message_id), ("native_capture", "chat-1", "new"))
        self.assertEqual((source.provider, source.conversation_id, source.message_id), ("flobrain", "chat-1", "new"))
        self.assertEqual((source.quote, found.value, found.claim_type), ("I moved to Lisbon", "Lisbon", "explicit"))

        client.calls.clear()
        off = capture(client, switch=CaptureSwitch())
        self.assertEqual((off.skipped, off.candidates, off.new_spaces), ("capture_off", (), ()))
        self.assertEqual(client.calls, [])

    def test_every_reason_not_to_capture_sends_nothing(self):
        cases = {
            "capture_off": [{"switch": CaptureSwitch()}, {"switch": CaptureSwitch(enabled="false")}],
            "chat_paused": [{"switch": CaptureSwitch(True, True)}, {"switch": CaptureSwitch(True, None)}],
            "not_the_user": [{"role": role} for role in ("assistant", "system", "tool", "unknown")],
            "too_short": [{"text": ""}, {"text": "ok thanks"}, {"text": "  " * 30 + "ok thanks" + "\n" * 30}],
        }
        for reason, variants in cases.items():
            for variant in variants:
                with self.subTest(reason, **variant):
                    client = answering(candidate("moved"))
                    self.assertEqual(capture(client, **variant).skipped, reason)
                    self.assertEqual(client.calls, [])

    def test_the_limit_itself_is_long_enough(self):
        settings = MemorySettings(capture_min_chars=5)
        self.assertIsNone(skip_reason(msg("m", " 12345 "), ON, settings))
        self.assertEqual(skip_reason(msg("m", " 1234 "), ON, settings), "too_short")


class CaptureTests(unittest.TestCase):
    def test_every_candidate_needs_review_whatever_the_policy_says(self):
        found = capture(answering(candidate("I moved to Lisbon", confidence=1.0))).candidates[0]
        self.assertEqual((found.requires_review, found.recommended_action), (True, "review"))

    def test_only_what_the_new_message_supports_is_kept(self):
        context = [msg("old", "I have two cats at home.")]
        client = FakeExtractionClient(lambda user: document(
            user,
            candidate("I have two cats", message_id="m1", space="pets"),
            candidate("I moved to Lisbon", message_id="m2", space="travel"),
        ))
        result = capture(client, context=context)
        self.assertEqual([item.evidence[0].quote for item in result.candidates], ["I moved to Lisbon"])
        self.assertEqual((result.context_only, result.new_spaces), (1, ("travel",)))

    def test_what_the_assistant_said_is_never_the_users_fact(self):
        context = [msg("old", "You should move to Berlin.", "assistant")]
        mixed = candidate("Yes, let's do that then")
        mixed["evidence"] = [
            {"record_id": "r1", "message_id": ref, "span_start": 0, "span_end": 1, "quote": quote}
            for ref, quote in (("m1", "move to Berlin"), ("m2", "Yes, let's do that then"))
        ]
        client = FakeExtractionClient(lambda user: document(user, candidate("move to Berlin", message_id="m1"), mixed))
        result = capture(client, "Yes, let's do that then.", context)
        self.assertEqual([item.claim_type for item in result.candidates], ["assistant_suggested"])
        self.assertEqual(result.context_only, 1)

    def test_the_model_sees_the_newest_context_in_order_and_no_more(self):
        client = answering()
        context = [msg(f"c{i}", f"Earlier message number {i}.") for i in range(9)]
        capture(client, context=[*context, msg("new", FACT)], capture_context_messages=3)
        prompt = client.calls[0]["user"]
        self.assertEqual(re.findall(r"number (\d)", prompt), ["6", "7", "8"])
        self.assertEqual(prompt.count(FACT), 1)
        self.assertLess(prompt.index("number 8"), prompt.index(FACT))

    def test_long_context_costs_no_extra_call_and_keeps_its_end(self):
        long = "Some old advice, \U0001f642 again. " * 2000 + "Shall we book the Porto trip?"
        for limit in range(120, 160):
            client = quoting("book the Porto trip", "I moved to Lisbon")
            result = capture(client, context=[msg("a", long, "assistant")], max_chunk_tokens=limit)
            self.assertEqual((len(client.calls), result.context_only, len(result.candidates)), (1, 1, 1))
        for limit in range(40, 100):  # also when there is room for less than one character
            client = answering()
            capture(client, context=[msg("a", "\U0001f642" * 2000, "assistant")], max_chunk_tokens=limit)
            self.assertEqual(len(client.calls), 1)

    def test_a_quote_from_shortened_context_keeps_its_real_position(self):
        long = "Some old advice. " * 2000 + "Shall we book the Porto trip?"
        both = candidate("")
        both["evidence"] = [
            {"record_id": "r1", "message_id": ref, "span_start": 0, "span_end": 1, "quote": quote}
            for ref, quote in (("m1", "book the Porto trip"), ("m2", "I moved to Lisbon"))
        ]
        found = capture(answering(both), context=[msg("a", long, "assistant")]).candidates[0]
        old, new = found.evidence
        self.assertEqual(long[old.span_start : old.span_end], "book the Porto trip")
        self.assertEqual(FACT[new.span_start : new.span_end], "I moved to Lisbon")

    def test_a_repeated_context_id_counts_once_as_its_newest_version(self):
        long = "Some old advice. " * 2000 + "Shall we book the Porto trip?"
        newest = "Shall we book the Porto trip?"
        both = candidate("")
        both["evidence"] = [
            {"record_id": "r1", "message_id": ref, "span_start": 0, "span_end": 1, "quote": quote}
            for ref, quote in (("m2", "book the Porto trip"), ("m3", "I moved to Lisbon"))
        ]
        client = answering(both)
        context = [msg("first", "Good morning."), *[msg("a", long, "assistant")] * 4, msg("a", newest, "assistant")]
        found = capture(client, context=context).candidates[0]
        self.assertEqual(newest[found.evidence[0].span_start : found.evidence[0].span_end], "book the Porto trip")
        self.assertEqual(client.calls[0]["user"].count("Porto"), 1)
        self.assertIn("Good morning.", client.calls[0]["user"])  # repeats do not push it out

    def test_a_long_message_is_read_without_paying_for_context(self):
        client = quoting("I moved to Lisbon")
        text = "Nothing much happened today. " * 100 + FACT
        result = capture(client, text, [msg("a", "Tell me more.", "assistant")], max_chunk_tokens=200)
        self.assertGreater(result.chunks_total, 1)
        self.assertNotIn("Tell me more", "".join(call["user"] for call in client.calls))
        source = result.candidates[0].evidence[0]
        self.assertEqual(text[source.span_start : source.span_end], source.quote)

    def test_known_spaces_are_passed_on(self):
        result = capture(answering(candidate("I moved to Lisbon", space="Homes")), spaces=STARTER_SPACES)
        self.assertEqual((result.candidates[0].space, result.new_spaces), ("home", ()))
        own = capture(answering(candidate("I moved to Lisbon", space="sailing")), spaces=[Space("sailing")])
        self.assertEqual((own.candidates[0].space, own.new_spaces), ("sailing", ()))

    def test_a_made_up_quote_is_dropped_and_counted(self):
        result = capture(answering(candidate("I moved to Porto"), candidate("I moved to Lisbon")))
        self.assertEqual((len(result.candidates), result.rejected_candidates), (1, 1))


class CaptureFailureTests(unittest.TestCase):
    def setUp(self):
        logger = logging.getLogger("memory.extraction.service")  # expected warnings
        logger.disabled = True
        self.addCleanup(setattr, logger, "disabled", False)

    def test_an_outage_can_be_retried_and_bad_output_cannot(self):
        with self.assertRaises(ExtractionUnavailable) as caught:
            capture(FakeExtractionClient(lambda user: ModelUnavailable("down")))
        self.assertIsInstance(caught.exception, ModelUnavailable)
        with self.assertRaises(ExtractionRejected) as caught:
            capture(FakeExtractionClient(lambda user: {"nonsense": FACT}))
        self.assertNotIsInstance(caught.exception, ModelUnavailable)
        self.assertNotIn("Lisbon", str(caught.exception))

    def test_a_partly_read_message_says_so_and_keeps_the_rest(self):
        text = "I moved to Lisbon in March. " + "Nothing much happened today. " * 100
        for failure, retryable in ((ModelUnavailable("down"), True), ({}, False)):
            client = FakeExtractionClient(
                lambda user: document(user, candidate("I moved to Lisbon")) if "Lisbon" in user else failure
            )
            result = capture(client, text, max_chunk_tokens=200)
            self.assertEqual((len(result.candidates), result.retryable), (1, retryable))
            self.assertEqual(result.chunks_failed, result.chunks_total - 1)

    def test_forbidden_text_never_reaches_the_model(self):
        client = answering(candidate("I moved to Lisbon"))
        for policy in (ExtractionPolicy(False), ExtractionPolicy(True, default_sensitivity="private_only")):
            with self.assertRaises(ExtractionNotAllowed):
                capture(client, policy=policy)
        self.assertEqual(client.calls, [])


def evidence(text, quote, message_id="m1", record_id="chat-1"):
    start = text.index(quote)
    return EvidenceDraft(record_id, message_id, start, start + len(quote), quote, "flobrain", record_id)


def memory(value, *sources, predicate="likes", **changes):
    values = {
        "kind": "fact", "subject": "user", "predicate": predicate, "value": value, "language": "en",
        "claim_type": "explicit", "confidence": 0.9, "evidence": sources, "tags": (), "requires_review": False,
        "recommended_action": "add", "dedup_key": dedup_key("fact", "user", predicate, value),
        "space": "home", "space_is_new": False, **changes,
    }
    return CandidateDraft(**values)


class MergeTests(unittest.TestCase):
    def setUp(self):
        self.sources = [evidence("I like tea", "like tea", f"m{i}") for i in range(4)]

    def test_same_claim_becomes_one_memory_with_all_evidence_in_any_order(self):
        a, b, c, d = self.sources
        parts = [
            memory("tea", a, b, tags=("drink",), confidence=0.9),
            memory("Tea ", b, c, tags=("breakfast",), confidence=0.6, space="other"),
            memory("TEA", d, claim_type="assistant_suggested", requires_review=True, space="health", space_is_new=True),
        ]
        merged = merge_candidates(parts)
        self.assertEqual(len(merged), 1)
        self.assertEqual(set(merged[0].evidence), {a, b, c, d})
        self.assertEqual(len(merged[0].evidence), 4)
        self.assertEqual((merged[0].tags, merged[0].confidence), (("breakfast", "drink"), 0.6))
        for order in itertools.permutations(parts):
            self.assertEqual(merge_candidates(order), merged)

    def test_different_claims_stay_apart_in_a_fixed_order(self):
        tea, dogs = memory("tea", self.sources[0]), memory("dogs", self.sources[1])
        self.assertEqual(set(merge_candidates([tea, dogs])), {tea, dogs})
        self.assertEqual(merge_candidates([tea, dogs]), merge_candidates([dogs, tea]))
        self.assertEqual(merge_candidates([]), ())

    def test_the_assistant_repeating_a_fact_does_not_weaken_it(self):
        own, echo = memory("tea", confidence=0.9), memory("tea", claim_type="assistant_suggested", confidence=0.4)
        for parts in ([own, echo], [echo, own]):
            merged, = merge_candidates(parts)
            self.assertEqual((merged.claim_type, merged.confidence, merged.requires_review), ("explicit", 0.9, True))

    def test_a_merge_is_as_strong_as_its_strongest_part(self):
        self.assertEqual(set(CLAIM_STRENGTH), set(CLAIM_TYPES))
        for first, second in itertools.product(CLAIM_TYPES, repeat=2):
            merged, = merge_candidates([memory("tea", claim_type=first), memory("tea", claim_type=second)])
            strength = CLAIM_STRENGTH.index
            self.assertEqual(strength(merged.claim_type), min(strength(first), strength(second)))
            if {first, second} & {"assistant_suggested", "third_party", "hypothetical"}:
                self.assertEqual((merged.requires_review, merged.recommended_action), (True, "review"))

    def test_review_is_kept_and_not_invented(self):
        plain = memory("tea")
        self.assertFalse(merge_candidates([plain, plain])[0].requires_review)
        for other in (replace(plain, requires_review=True), replace(plain, space="work")):
            merged, = merge_candidates([plain, other])
            self.assertEqual((merged.requires_review, merged.recommended_action), (True, "review"))
        self.assertTrue(merge_candidates([memory("tea", space="pets", space_is_new=True)])[0].requires_review)

    def test_space(self):
        def space(*names, new=()):
            merged, = merge_candidates([memory("tea", space=name, space_is_new=name in new) for name in names])
            return merged.space, merged.space_is_new
        self.assertEqual(space("work", "home", "work"), ("work", False))
        self.assertEqual(space("work", "home"), ("home", False))
        self.assertEqual(space("other", "other", "work"), ("work", False))
        self.assertEqual(space("pets", "pets", new=("pets",)), ("pets", True))
        known_later = [memory("tea", space="pets", space_is_new=True), memory("tea", space="pets")]
        self.assertFalse(merge_candidates(known_later)[0].space_is_new)


class FakeStore:
    def __init__(self, *messages, error=None):
        self.found = {SourceRef("flobrain", "chat-1", item.message_id): item for item in messages}
        self.error = error
        self.calls = []

    async def load_messages(self, refs):
        self.calls.append(refs)
        if self.error:
            raise self.error
        return {ref: self.found[ref] for ref in refs if ref in self.found}


def open_them(sources, store, tokens=600):
    return asyncio.run(open_originals(sources, store, MemorySettings(originals_tokens=tokens)))


class OriginalsTests(unittest.TestCase):
    LONG = "Early words here. " * 300 + "The exam is on 14 May in room 2015." + " Later words here." * 300

    def test_text_around_each_quote_within_the_limit(self):
        store = FakeStore(msg("m1", self.LONG), msg("m2", "Bring a calculator.", "assistant"))
        sources = [evidence(self.LONG, "on 14 May"), evidence("Bring a calculator.", "calculator", "m2")]
        for tokens in (20, 21, 50, 200, 600):
            result = open_them(sources, store, tokens)
            self.assertEqual(result.not_opened, ())
            self.assertEqual([item for passage in result.passages for item in passage.quotes], sources)
            self.assertLessEqual(sum(count_tokens(passage.text) for passage in result.passages), tokens)
            for passage in result.passages:
                original = store.found[passage.source].text
                self.assertEqual(original[passage.start : passage.start + len(passage.text)], passage.text)
        first, second = result.passages
        self.assertGreater(count_tokens(first.text), 550)  # room the short message left is used
        self.assertIn("The exam is on 14 May in room 2015.", first.text)
        self.assertEqual((second.text, second.role), ("Bring a calculator.", "assistant"))
        self.assertEqual(len(store.calls), 5)  # one per call, for all messages together

    def test_no_half_words_or_numbers_at_the_edges(self):
        whole = set(self.LONG.split())
        for tokens in range(4, 60):
            passage, = open_them([evidence(self.LONG, "14 May")], FakeStore(msg("m1", self.LONG)), tokens).passages
            self.assertLessEqual(set(passage.text.split()), whole)

    def test_quotes_come_before_surrounding_text(self):
        texts = [f"{'before ' * 200}quote number {i} here{' after' * 200}" for i in range(5)]
        sources = [evidence(text, f"quote number {i} here", f"m{i}") for i, text in enumerate(texts)]
        store = FakeStore(*(msg(f"m{i}", text) for i, text in enumerate(texts)))
        needed = sum(count_tokens(item.quote) for item in sources)
        self.assertEqual(open_them(sources, store, needed).not_opened, ())
        short = open_them(sources, store, needed - 1)
        self.assertEqual([(item.evidence, item.reason) for item in short.not_opened], [(sources[-1], "no_room")])

    def test_equally_long_originals_share_the_surrounding_text(self):
        texts = [f"{'before ' * 200}quote number {i} here{' after' * 200}" for i in range(3)]
        sources = [evidence(text, f"quote number {i} here", f"m{i}") for i, text in enumerate(texts)]
        result = open_them(sources, FakeStore(*(msg(f"m{i}", text) for i, text in enumerate(texts))), 300)
        sizes = [count_tokens(passage.text) for passage in result.passages]
        self.assertGreater(min(sizes), 80)

    def test_a_number_is_never_cut_in_two(self):
        cases = [
            ("\u9884\u7b97\u662f12500\u6b27\u5143\uff0c\u53a8\u623f\u8981\u5728\u516d\u6708\u4e4b\u524d",
             "\u9884\u7b97\u662f", "12500"),  # no spaces: "the budget is 12500 euros, ..."
            ("Rent is 12500/month for the flat.", "/month", "12500"),
            ("budget:4,500euros", "budget:", "4,500"),
            ("Now we pay 12 500 euros each month.", "euros", "12 500"),
            ("Each month we pay 12 500 euros.", "we pay", "12 500"),
        ]
        for text, quote, number in cases:
            for tokens in range(count_tokens(quote), 20):
                passage, = open_them([evidence(text, quote)], FakeStore(msg("m1", text)), tokens).passages
                with self.subTest(passage.text):
                    self.assertIn(quote, passage.text)
                    if re.search(r"\d", passage.text):
                        self.assertIn(number, passage.text)

    def test_overlapping_quotes_pay_for_shared_text_once(self):
        text = "We will repaint the small kitchen and the long hallway before the summer party in June."
        sources = [
            evidence(text, quote) for quote in
            ("repaint the small kitchen and the long", "small kitchen and the long hallway before", "the summer party")
        ]
        joined = "repaint the small kitchen and the long hallway before"
        needed = count_tokens(joined) + count_tokens("the summer party")
        self.assertGreater(sum(count_tokens(item.quote) for item in sources), needed)
        result = open_them(sources, FakeStore(msg("m1", text)), needed)
        self.assertEqual(result.not_opened, ())
        self.assertLessEqual(sum(count_tokens(passage.text) for passage in result.passages), needed)

    def test_a_huge_original_is_not_read_again_for_every_quote(self):
        text = "word 123 " * 300_000
        sources = [
            EvidenceDraft("chat-1", "m1", i * 90, i * 90 + 8, "word 123", "flobrain", "chat-1") for i in range(20)
        ]
        with mock.patch("memory.capture.originals.count_tokens", side_effect=count_tokens) as counted:
            open_them(sources, FakeStore(msg("m1", text)))
        self.assertLess(sum(len(call.args[0]) for call in counted.call_args_list), len(text))

    def test_quotes_close_together_share_one_passage(self):
        text = "I play chess on Mondays and tennis on Fridays."
        sources = [evidence(text, "chess on Mondays"), evidence(text, "tennis on Fridays")]
        passage, = open_them(sources, FakeStore(msg("m1", text))).passages
        self.assertEqual((passage.text, passage.quotes), (text, tuple(sources)))

    def test_deleted_and_changed_originals_are_reported_not_invented(self):
        text = "I play chess on Mondays."
        good, gone, edited = (evidence(text, "chess", name) for name in ("m1", "m2", "m3"))
        result = open_them([gone, good, edited], FakeStore(msg("m1", text), msg("m3", "I play tennis now, not much else.")))
        self.assertEqual([passage.quotes for passage in result.passages], [(good,)])
        reasons = [(item.evidence, item.reason) for item in result.not_opened]
        self.assertEqual(reasons, [(gone, "missing"), (edited, "changed")])

    def test_a_failing_store_is_not_a_deletion_and_logs_no_text(self):
        sources = [evidence(FACT, "Lisbon"), evidence(FACT, "March", "m2")]
        with self.assertLogs("memory.capture.originals", "WARNING") as logs:
            result = open_them(sources, FakeStore(error=OSError(f"cannot read {FACT}")))
        self.assertEqual([item.reason for item in result.not_opened], ["unavailable"] * 2)
        self.assertEqual(result.passages, ())
        self.assertNotIn("Lisbon", "".join(logs.output))

    def test_a_wrong_answer_of_the_store_does_not_raise(self):
        source = evidence(FACT, "Lisbon")
        ref = SourceRef("flobrain", "chat-1", "m1")
        answers = ((None, "unavailable"), ([msg("m1", FACT)], "unavailable"), ({ref: msg("m1", None)}, "changed"))
        for answer, reason in answers:
            store = FakeStore()
            store.load_messages = mock.AsyncMock(return_value=answer)
            with self.subTest(reason), self.assertLogs("memory.capture.originals") as logs:
                logging.getLogger("memory.capture.originals").info("one line, so that no warning is fine too")
                result = open_them([source], store)
            self.assertEqual([item.reason for item in result.not_opened], [reason])
            self.assertNotIn("Lisbon", "".join(logs.output))

    def test_no_evidence_asks_the_store_nothing(self):
        store = FakeStore()
        self.assertEqual(open_them([], store).passages, ())
        self.assertEqual(store.calls, [])


class ThinTests(unittest.TestCase):
    def test_enough_only_when_every_topic_word_is_covered_and_something_is_added(self):
        dentist = memory("Dr. Vale", predicate="has_dentist", tags=("health",))
        for question, thin in {
            "Who is my dentist?": False,
            "What is my DENTIST'S health contact?": True,  # nothing about a contact
            "When is my dentist appointment?": True,
            "When do I see Dr. Vale?": True,
            "Is Dr. Vale my dentist?": True,  # the memory adds nothing to the question
        }.items():
            with self.subTest(question):
                self.assertEqual(is_thin(question, dentist), thin)

    def test_a_question_without_a_topic_word_opens_the_originals(self):
        for question in ("What should I do?", "What is it about?", "???", ""):
            self.assertTrue(is_thin(question, memory("homework", predicate="has")), question)

    def test_the_predicate_alone_is_not_an_answer(self):
        self.assertTrue(is_thin("Who is my dentist?", memory("dentist", predicate="visits")))
        self.assertFalse(is_thin("Who works at Acme?", memory("Acme", predicate="works_at", subject="Dana")))


def case(key, question, details, claims, *texts):
    """``claims``: (predicate, value, message number, quote)."""
    sources = [msg(f"{key}-{i}", text) for i, text in enumerate(texts)]
    return DetailCase(
        key, question, details,
        tuple(
            memory(value, evidence(texts[i], quote, f"{key}-{i}"), predicate=predicate)
            for predicate, value, i, quote in claims
        ),
        {SourceRef("flobrain", "chat-1", item.message_id): item for item in sources},
    )


# Invented people, places and plans.
CASES = [
    case("exam", "When and where is my chemistry exam?", ("14 May", "room 12"),
         [("has_exam", "chemistry", 0, "my chemistry exam")],
         "Quick update: my chemistry exam is on 14 May at nine, in room 12 of the old building."),
    case("dentist", "Who is my dentist?", ("Dr. Vale",), [("has_dentist", "Dr. Vale", 0, "Dr. Vale")],
         "My dentist is Dr. Vale, she is great."),
    case("diet", "Which foods should I not eat?", ("peanuts", "shellfish"),
         [("avoids_food", "peanuts", 0, "I can't eat peanuts"), ("has", "a food allergy", 1, "allergy")],
         "Remember that I can't eat peanuts.", "The new allergy test says shellfish is out as well."),
    case("budget", "How much can I spend on the kitchen?", ("4,500 euros",),
         [("plans", "a new kitchen", 0, "redo the kitchen")],
         "We want to redo the kitchen this summer. " + "Tiles are still open. " * 20 + "At most 4,500 euros in total."),
]


class DetailTests(unittest.TestCase):
    def measure(self, cases, **settings):
        return asyncio.run(measure_detail(cases, MemorySettings(**settings)))

    def test_compression_keeps_needed_detail(self):
        report = self.measure(CASES)
        self.assertEqual((report.details, report.opened), (6, 3))  # the dentist needs no originals
        self.assertAlmostEqual(report.short_only, 2 / 6)
        self.assertEqual((report.short_and_opened, report.originals_only), (1.0, 1.0))
        self.assertTrue(report.as_good)

    def test_lost_detail_is_caught(self):
        tight = self.measure(CASES, originals_tokens=12)
        self.assertLess(tight.short_and_opened, tight.originals_only)
        self.assertIn("budget", tight.worse)
        self.assertFalse(tight.as_good)
        forgotten = self.measure([*CASES[:3], replace(CASES[3], memories=())])
        self.assertEqual(forgotten.worse, ("budget",))

    def test_a_detail_is_whole_words(self):
        report = self.measure([case("year", "Year?", ("14",), [], "It was 2014.")])
        self.assertEqual(report.originals_only, 0)

    def test_nothing_to_measure_is_an_error(self):
        for cases in ([], [replace(CASES[0], details=())], [replace(CASES[0], details=("?",))]):
            with self.assertRaises(ValueError):
                self.measure(cases)


class FinalReviewTests(unittest.TestCase):
    def test_a_long_context_is_checked_before_it_is_cut(self):
        for secret in ("my password is Xk9vTq27LmPz ", "I was diagnosed with a rare thing called Xk9vTq27LmPz "):
            for length in range(4000, 4500, 20):
                text = "intro " * 20 + secret + ("so please note it down. " * 400)[:length]
                client = answering()
                capture(client, "Thanks, I moved to Lisbon in March and like it.", [msg("a", text)])
                self.assertNotIn("Xk9vTq27", client.calls[0]["user"])


if __name__ == "__main__":
    unittest.main()
