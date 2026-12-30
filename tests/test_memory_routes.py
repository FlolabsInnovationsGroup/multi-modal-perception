"""The memory routes and the OpenAI client behind them, offline with a fake OpenAI client.

Run from the repository root:
    python -m unittest discover -s tests -p "test_memory_routes.py"
"""

import asyncio
import json
import os
import re
import unittest
from types import SimpleNamespace
from unittest import mock

import httpx
import openai

import main
from api import memory_routes
from memory.extraction.schema import json_schema
from memory.history.summary import SCHEMA as SUMMARY_SCHEMA
from memory.model import ModelUnavailable
from memory.openai_model import OpenAIJsonModel
from memory.ranking.rerank import SCHEMA as RANK_SCHEMA
from tests.memory_fakes import candidate, document

KEY = "test-service-key-redacted-0123456789abcdef"
POLICY = {"allow_external_extraction": True}
REQUEST = httpx.Request("POST", "https://provider.test")


def status_error(kind, status):
    return kind("SECRET provider text", response=httpx.Response(status, request=REQUEST), body=None)


class FakeOpenAI:
    """Answers with ``respond(user_prompt)``: a dict, raw text, or an exception to raise."""

    def __init__(self, respond, finish_reason="stop"):
        self.calls, self.respond, self.finish_reason = [], respond, finish_reason
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    async def _create(self, **kwargs):
        self.calls.append(kwargs)
        answer = self.respond(kwargs["messages"][1]["content"])
        if isinstance(answer, Exception):
            raise answer
        content = answer if isinstance(answer, str) or answer is None else json.dumps(answer)
        choice = SimpleNamespace(finish_reason=self.finish_reason, message=SimpleNamespace(content=content))
        return SimpleNamespace(choices=[choice], usage=SimpleNamespace(total_tokens=11))


def quoting(*quotes, **changes):
    return FakeOpenAI(lambda user: document(user, *(candidate(quote, **changes) for quote in quotes if quote in user)))


def message(text, role="user", message_id="m-1"):
    return {"message_id": message_id, "role": role, "text": text}


def conversation(*messages, record_id="c-1", provider="chatgpt"):
    return {"record_id": record_id, "provider": provider, "messages": list(messages)}


def extract_body(text="I like tea", **changes):
    return {"records": [conversation(message(text))], "policy": POLICY, **changes}


class RouteTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        patcher = mock.patch.dict(os.environ, {"MULTIMODAL_API_KEY": KEY, "OPENAI_API_KEY": "test-provider-key-redacted"})
        patcher.start()
        self.addCleanup(patcher.stop)

    async def post(self, path, body, fake=None, key=KEY):
        content = body if isinstance(body, (str, bytes)) else json.dumps(body)
        transport = httpx.ASGITransport(app=main.app)
        with mock.patch.object(memory_routes, "_client", return_value=fake):
            async with httpx.AsyncClient(transport=transport, base_url="http://service.test") as client:
                return await client.post(f"/memory/{path}", content=content, headers={"Authorization": f"Bearer {key}"})

    def assert_error(self, response, status, code, retryable=False):
        body = response.json()
        self.assertEqual((response.status_code, body["code"], body["retryable"]), (status, code, retryable), body)
        self.assertEqual(body.keys(), {"detail", "code", "retryable"})
        self.assertNotIn("SECRET", response.text)


class WorkingTests(RouteTests):
    async def test_extract(self):
        fake = quoting("I like tea", space="Drinks")
        body = extract_body(spaces=[{"key": "work"}])
        response = await self.post("extract", body, fake)
        self.assertEqual(response.status_code, 200, response.text)
        result = response.json()
        draft = result["drafts"][0]
        self.assertEqual((draft["claim_type"], draft["space"], draft["space_is_new"], draft["requires_review"]),
                         ("explicit", "drinks", True, True))
        self.assertEqual(draft["evidence"][0], {
            "record_id": "c-1", "message_id": "m-1", "span_start": 0, "span_end": 10, "quote": "I like tea",
            "provider": "chatgpt", "conversation_id": "c-1"})
        self.assertEqual((result["new_spaces"], result["chunks_failed"], result["total_tokens"]), (["drinks"], 0, 11))
        self.assertNotIn("academics", fake.calls[0]["messages"][1]["content"])

    async def test_import_holds_back_secrets_and_health(self):
        fake = quoting("I like tea")
        records = [conversation(message("I like tea"), message("my password is hunter2-blue", message_id="m-2"),
                                message("I was diagnosed with asthma", message_id="m-3")),
                   conversation(message("I like jazz"), record_id="c-2")]
        response = await self.post("import", {"records": records, "policy": POLICY, "excluded": ["c-2"]}, fake)
        self.assertEqual(response.status_code, 200, response.text)
        sent = fake.calls[0]["messages"][1]["content"]
        for text in ("hunter2", "asthma", "jazz"):
            self.assertNotIn(text, sent)
        result = response.json()
        self.assertEqual((len(result["drafts"]), result["failed"], result["summary"]["withheld_by_category"]),
                         (1, [], {"password": 1, "health": 1}))

    async def test_import_reports_a_failed_conversation_and_keeps_the_rest(self):
        fake = FakeOpenAI(lambda user: openai.APIConnectionError(request=REQUEST) if "jazz" in user
                          else document(user, candidate("I like tea")))
        records = [conversation(message("I like tea")), conversation(message("I like jazz"), record_id="c-2")]
        response = await self.post("import", {"records": records, "policy": POLICY}, fake)
        self.assertEqual((response.status_code, len(response.json()["drafts"]), response.json()["failed"]),
                         (200, 1, [{"conversation_id": "c-2", "error": "unavailable", "retryable": True}]))

    async def test_extract_holds_back_secrets_and_health_too(self):
        records = [conversation(message("I like tea", role="unknown"), message("my password is hunter2-blue", message_id="m-2"),
                                message("I was diagnosed with asthma", message_id="m-3"))]
        for consent, withheld in ((False, {"password": 1, "health": 1}), (True, {"password": 1})):
            fake = quoting("I like tea")
            result = (await self.post("extract", {"records": records, "policy": POLICY, "health_consent": consent}, fake)).json()
            sent = fake.calls[0]["messages"][1]["content"]
            self.assertEqual((result["withheld_by_category"], "hunter2" in sent, "asthma" in sent), (withheld, False, consent))

    async def test_health_consent_works_for_import_and_capture(self):
        text = "I was diagnosed with asthma"
        fake = quoting()
        await self.post("import", {"records": [conversation(message(text))], "policy": POLICY, "health_consent": True}, fake)
        body = {"chat_id": "7", "message": message(text), "policy": POLICY}
        refused = await self.post("capture", {**body, "switch": {"enabled": True}}, fake)
        self.assertEqual((refused.json()["skipped"], len(fake.calls)), ("health_without_consent", 1))
        await self.post("capture", {**body, "switch": {"enabled": True, "health_consent": True}}, fake)
        self.assertEqual(len(fake.calls), 2)

    async def test_the_users_spaces_reach_import_and_capture(self):
        spaces = [{"key": "Drone Racing"}]
        for path, body in (("import", {"records": [conversation(message("I like tea very much"))]}),
                           ("capture", {"chat_id": "7", "message": message("I like tea very much"), "switch": {"enabled": True}})):
            fake = quoting("I like tea", space="drone racing")
            result = (await self.post(path, {**body, "policy": POLICY, "spaces": spaces}, fake)).json()
            draft = (result.get("drafts") or result.get("candidates"))[0]
            self.assertEqual((draft["space"], draft["space_is_new"]), ("Drone Racing", False), path)

    async def test_a_large_excluded_conversation_does_not_count(self):
        records = [conversation(message("word " * 60_000)), conversation(message("I like tea"), record_id="c-2")]
        response = await self.post("import", {"records": records, "policy": POLICY, "excluded": ["c-1"]}, quoting("I like tea"))
        self.assertEqual((response.status_code, len(response.json()["drafts"])), (200, 1))

    async def test_a_failed_conversation_is_listed_once(self):
        fake = FakeOpenAI(lambda user: document(user, candidate("I like tea")) if "I like tea" in user else openai.APIConnectionError(request=REQUEST))
        records = [conversation(message("I like tea")), conversation(message("word " * 4000), record_id="c-2")]
        for path in ("extract", "import"):
            result = (await self.post(path, {"records": records, "policy": POLICY}, fake)).json()
            self.assertEqual(result["failed"], [{"conversation_id": "c-2", "error": "unavailable", "retryable": True}])

    async def test_half_an_emoji_in_a_request_becomes_one_sign(self):
        fake = quoting("I like tea")
        response = await self.post("extract", json.dumps(extract_body("\ud83d I like tea \U0001f375")), fake)
        self.assertEqual((response.status_code, response.json()["drafts"][0]["evidence"][0]["span_start"]), (200, 2), response.text)
        self.assertIn("? I like tea \U0001f375", fake.calls[0]["messages"][1]["content"])

    async def test_total_tokens_adds_up_all_calls(self):
        records = [conversation(message("I like tea"), record_id=str(i)) for i in range(3)]
        self.assertEqual((await self.post("extract", {"records": records, "policy": POLICY}, quoting())).json()["total_tokens"], 33)

    async def test_history_for_the_website_and_what_was_left_out(self):
        turns = [{"turn_id": "1", "role": "user", "text": "hello"}]
        recalled = [{"turn_id": f"r{i}", "role": "user", "text": f"old {i}"} for i in range(15)]
        body = {"question": " ", "ceiling": 9000, "chat_kind": "brain", "turns": turns, "recalled": recalled, "question_files": ["plan.pdf"]}
        result = (await self.post("history", body)).json()
        self.assertEqual(result["left_out"]["recalled"], 5)
        self.assertIn("plan.pdf", result["messages"][0]["content"])
        website = (await self.post("history", {**body, "chat_kind": "website"})).json()
        self.assertEqual(website["messages"], [{"role": "user", "content": "hello"}])

    async def test_capture_on_and_off(self):
        text = "I moved to Lisbon in March"
        body = {"chat_id": "7", "message": message(text), "context": [message("Where are you?", "assistant", "m-0")],
                "switch": {"enabled": True}, "policy": POLICY}
        fake = quoting(text, message_id="m2")
        result = (await self.post("capture", body, fake)).json()
        self.assertEqual((len(result["candidates"]), result["candidates"][0]["requires_review"], result["import_method"]),
                         (1, True, "native_capture"))
        fake = quoting(text)
        result = (await self.post("capture", {**body, "switch": {"enabled": False}}, fake)).json()
        self.assertEqual((result["skipped"], result["candidates"], fake.calls), ("capture_off", [], []))

    async def test_rank_and_its_fallback(self):
        items = [{"key": k, "text": f"text {k}", "may_leave": k != "private"} for k in ("a", "private", "b")]
        body = {"question": "Which?", "items": items}
        fake = FakeOpenAI(lambda user: {"scores": [{"ref": 1, "score": 0.1}, {"ref": 2, "score": 0.9}]})
        result = (await self.post("rank", body, fake)).json()
        self.assertEqual((result["keys"], result["fallback"]), (["b", "private", "a"], None))
        self.assertNotIn("private", fake.calls[0]["messages"][1]["content"])
        down = await self.post("rank", body, FakeOpenAI(lambda user: openai.APIConnectionError(request=REQUEST)))
        self.assertEqual((down.status_code, down.json()["keys"], down.json()["fallback"]), (200, ["a", "private", "b"], "unavailable"))

    async def test_summarise(self):
        turns = [{"turn_id": "1", "role": "user", "text": "Let us meet on 5 May"}, {"turn_id": "2", "role": "assistant", "text": "Fine"}]
        body = {"turns": turns, "may_leave": True}
        result = (await self.post("summarise", body, FakeOpenAI(lambda user: {"summary": "They meet on 5 May."}))).json()
        self.assertEqual((result["turn_ids"], result["text"]), (["1", "2"], "They meet on 5 May."))
        self.assert_error(await self.post("summarise", body, FakeOpenAI(lambda user: {"summary": "They meet on 6 May."})), 502, "invalid_output")

    async def test_history_needs_no_model(self):
        turns = [{"turn_id": str(i), "role": "user" if i % 2 else "assistant", "text": f"turn {i} " + "word " * 40} for i in range(100)]
        body = {"question": "Where?", "ceiling": 1500, "chat_kind": "brain", "turns": turns,
                "summaries": [{"turn_ids": ["0", "1"], "text": "The start."}],
                "recalled": [{"turn_id": "12", "role": "user", "text": "The key is under the pot"}],
                "documents": [{"chunk_id": "d", "file_name": "plan.pdf", "text": "Chapter one"}]}
        response = await self.post("history", body, None)
        self.assertEqual(response.status_code, 200, response.text)
        result = response.json()
        self.assertLessEqual(result["tokens"], 1500)
        self.assertEqual(result["recent_turn_ids"][-1], "99")
        for text in ("The start.", "under the pot", "Chapter one", "plan.pdf"):
            self.assertIn(text, result["messages"][0]["content"])
        self.assertTrue(result["messages"][-1]["content"].startswith("turn 99 "))


class ErrorTests(RouteTests):
    async def test_every_route_needs_the_service_key(self):
        for path in ("extract", "import", "capture", "rank", "summarise", "history"):
            with self.subTest(path):
                self.assertEqual((await self.post(path, {}, key="wrong")).status_code, 401)
                self.assert_error(await self.post(path, {}), 422, "invalid_request")

    async def test_failures_say_whether_to_try_again(self):
        cases = [
            (openai.APITimeoutError(REQUEST), 503, "model_unavailable", True),
            (status_error(openai.RateLimitError, 429), 503, "model_unavailable", True),
            (status_error(openai.InternalServerError, 500), 503, "model_unavailable", True),
            (status_error(openai.BadRequestError, 400), 502, "invalid_output", False),
            ("SECRET not json", 502, "invalid_output", False),
            ({"SECRET": 1}, 502, "invalid_output", False),
            (None, 502, "invalid_output", False),
        ]
        for answer, status, code, retryable in cases:
            for path in ("extract", "import"):
                with self.subTest(path=path, answer=repr(answer)[:40]), self.assertLogs("memory", "WARNING") as logs:
                    response = await self.post(path, extract_body("SECRET source"), FakeOpenAI(lambda user, a=answer: a))
                    self.assert_error(response, status, code, retryable)
                    self.assertNotIn("SECRET", " ".join(logs.output))

    async def test_an_answer_that_was_cut_off_is_not_used(self):
        for reason in ("length", "content_filter"):
            fake = FakeOpenAI(lambda user: document(user, candidate("I like tea")), finish_reason=reason)
            self.assert_error(await self.post("extract", extract_body(), fake), 502, "invalid_output")

    async def test_half_an_emoji_in_an_answer_is_refused(self):
        fake = FakeOpenAI(lambda user: json.dumps(document(user, candidate("I like tea", value="\ud83d"))))
        self.assert_error(await self.post("extract", extract_body(), fake), 502, "invalid_output")

    async def test_forbidden_text_is_never_sent(self):
        fake = quoting("I like tea")
        for path, body in (("extract", extract_body(policy={"allow_external_extraction": False})),
                           ("import", extract_body(policy={**POLICY, "default_sensitivity": "private_only"})),
                           ("summarise", {"turns": [{"turn_id": "1", "role": "user", "text": "x"}], "may_leave": False})):
            with self.subTest(path):
                self.assert_error(await self.post(path, body, fake), 403, "not_allowed")
        self.assertEqual(fake.calls, [])

    async def test_bad_requests_are_refused_without_repeating_them(self):
        twice = [conversation(message("a")), conversation(message("b"))]
        cases = [
            ("extract", "{SECRET"), ("extract", "[" * 100_000), ("extract", b"\xff\xfe"), ("extract", extract_body(SECRET=1)),
            ("extract", extract_body(records=twice)), ("extract", extract_body(spaces=[{"key": "Work"}, {"key": "work"}])),
            ("extract", extract_body(policy={"allow_external_extraction": "false"})), ("extract", extract_body(policy={})),
            ("extract", {**extract_body(), "records": [conversation(message("a", role="SECRET"))]}),
            ("rank", {"question": "?", "items": [{"key": "a", "text": "SECRET"}]}),
            ("summarise", {"turns": [], "may_leave": True}),
            ("summarise", {"turns": [{"turn_id": str(i), "role": "user", "text": "a"} for i in range(201)], "may_leave": True}),
            ("extract", extract_body(spaces=[{"key": f"s{i}"} for i in range(101)])),
            ("extract", {**extract_body(), "records": [conversation(message("a"), message("b"))]}),
            ("rank", {"question": "?", "items": [{"key": "a", "text": "x", "may_leave": True}] * 2}),
            ("history", {"question": "?", "ceiling": 9, "chat_kind": "SECRET", "turns": []}),
        ]
        for path, body in cases:
            with self.subTest(path=path, body=str(body)[:60]):
                self.assert_error(await self.post(path, body, quoting()), 422, "invalid_request")

    async def test_too_large(self):
        fake = quoting()
        with mock.patch.dict(os.environ, {"MEMORY_MAX_REQUEST_KB": "1"}):
            self.assert_error(await self.post("extract", extract_body("x" * 2000), fake), 413, "too_large")
        with mock.patch.dict(os.environ, {"MEMORY_MAX_REQUEST_CHUNKS": "2"}):
            for path in ("extract", "import"):
                self.assert_error(await self.post(path, extract_body("word " * 6000), fake), 413, "too_large")
        self.assertEqual(fake.calls, [])

    async def test_a_paste_of_the_largest_size_fits(self):
        response = await self.post("extract", extract_body("word " * 40_000), quoting())
        self.assertEqual(response.status_code, 200, response.text[:200])

    async def test_without_an_openai_key(self):
        with mock.patch.dict(os.environ):
            del os.environ["OPENAI_API_KEY"]
            self.assert_error(await self.post("extract", extract_body()), 503, "not_configured")
            off = {"chat_id": "7", "message": message("I moved to Lisbon in March " * 9000), "switch": {"enabled": False}, "policy": POLICY}
            self.assertEqual((await self.post("capture", off)).json()["skipped"], "capture_off")
            ranked = await self.post("rank", {"question": "?", "items": [{"key": k, "text": k, "may_leave": True} for k in "ab"]})
            self.assertEqual((ranked.json()["keys"], ranked.json()["fallback"]), (["a", "b"], "not_configured"))

    async def test_a_wrong_key_is_not_worth_another_try(self):
        for kind, status in ((openai.AuthenticationError, 401), (openai.PermissionDeniedError, 403), (openai.NotFoundError, 404)):
            for path in ("extract", "import"):
                fake = FakeOpenAI(lambda user: status_error(kind, status))
                self.assert_error(await self.post(path, extract_body(), fake), 503, "not_configured")
                self.assertEqual(len(fake.calls), 1)

    async def test_a_wrong_setting_is_a_proper_error(self):
        with mock.patch.dict(os.environ, {"MEMORY_RERANK_TOP": "many"}):
            self.assert_error(await self.post("extract", extract_body(), quoting()), 503, "not_configured")

    async def test_work_stops_when_the_caller_has_gone(self):
        fake = quoting()
        started, stopped = asyncio.Event(), asyncio.Event()

        async def slow(**kwargs):
            started.set()
            try:
                await asyncio.sleep(30)
            finally:
                stopped.set()

        fake.chat.completions.create = slow
        with mock.patch.object(memory_routes.Request, "is_disconnected", mock.AsyncMock(return_value=True)):
            self.assert_error(await self.post("extract", extract_body(), fake), 499, "caller_gone")
        self.assertTrue(started.is_set() and stopped.is_set())


class ModelCallTests(RouteTests):
    async def test_the_request_to_openai(self):
        fake = quoting()
        await self.post("extract", extract_body(), fake)
        call = fake.calls[0]
        self.assertEqual((call["model"], call["store"], call["max_completion_tokens"], call["temperature"]),
                         (memory_routes.DEFAULT_MODEL, False, 8000, 0))
        self.assertEqual((call["reasoning_effort"], call["timeout"]), (memory_routes.REASONING_EFFORT, 60))
        wanted = call["response_format"]["json_schema"]
        self.assertEqual((call["response_format"]["type"], wanted["strict"], wanted["schema"]), ("json_schema", True, json_schema()))

    def test_schemas_keep_openais_strict_rules(self):
        """Every object lists all its properties as required and allows no others; the name is plain."""
        def check(node):
            if isinstance(node, dict):
                if node.get("type") == "object":
                    self.assertIs(node["additionalProperties"], False)
                    self.assertEqual(sorted(node["required"]), sorted(node["properties"]))
                for child in node.values():
                    check(child)
        for schema in (json_schema(), SUMMARY_SCHEMA, RANK_SCHEMA):
            check(schema)

    async def test_an_outage_is_reported_without_the_providers_text(self):
        for error in (status_error(openai.InternalServerError, 500), openai.APIConnectionError(message="SECRET", request=REQUEST)):
            model = OpenAIJsonModel(FakeOpenAI(lambda user, e=error: e), "m", max_output_tokens=10)
            with self.assertRaises(ModelUnavailable) as caught:
                await model.complete_json(system="s", user="u", schema={}, timeout_s=1)
            self.assertNotIn("SECRET", str(caught.exception))
            self.assertIsNone(caught.exception.__cause__)

    def test_the_real_client_does_not_retry_by_itself(self):
        memory_routes._client.cache_clear()
        self.addCleanup(memory_routes._client.cache_clear)
        self.assertEqual(memory_routes._client().max_retries, 0)

    def test_the_guide_names_every_route(self):
        guide = open("docs/memory/README.md", encoding="utf-8").read()
        paths = {route.path for route in memory_routes.router.routes}
        self.assertEqual(paths, set(re.findall(r"### `POST (/memory/\w+)`", guide)))


class FinalReviewTests(RouteTests):
    async def test_a_description_with_a_secret_is_not_sent(self):
        fake = quoting("I like tea")
        spaces = [{"key": "Work", "description": "password is Hunter22x"}, {"key": "Home", "description": "family"}]
        await self.post("extract", extract_body(spaces=spaces), fake)
        sent = fake.calls[0]["messages"][1]["content"]
        self.assertNotIn("Hunter22x", sent)
        self.assertIn("family", sent)

    async def test_no_way_around_the_check_of_the_spaces(self):
        for space in ({"key": "Work", "description": " " * 1000 + "password is Hunter22x"},
                      {"key": "Work", "description": "a  " * 30 + "password is Hunter22x"},
                      {"key": "Wifi password", "description": ": Hunter22x"}, {"key": "password", "description": "Hunter22x"}):
            fake = quoting("I like tea")
            response = await self.post("extract", extract_body(spaces=[space]), fake)
            self.assertEqual(response.status_code, 200, response.text)
            self.assertNotIn("Hunter22x", fake.calls[0]["messages"][1]["content"])
        fake = quoting("I like tea")
        response = await self.post("extract", extract_body(spaces=[{"key": "password is Hunter22x"}]), fake)
        self.assert_error(response, 422, "invalid_request")
        self.assertEqual((fake.calls, "Hunter22x" in response.text), ([], False))

    async def test_review_cannot_be_switched_off_yet(self):
        """Until the real model was measured (Ahsan, 2026-12-30)."""
        for path, body in (("extract", extract_body()), ("import", extract_body())):
            for value, status in ((True, 200), (False, 422), (None, 422), (0, 422), ("true", 422)):
                response = await self.post(path, body | {"policy": POLICY | {"require_review": value}}, quoting("I like tea"))
                self.assertEqual(response.status_code, status, (path, value))
        self.assertTrue(all(draft["requires_review"] for draft in (await self.post("extract", extract_body(), quoting("I like tea"))).json()["drafts"]))

    async def test_a_model_that_refuses_our_requests(self):
        body = {"records": [conversation(message(f"text {n}"), record_id=f"c-{n}") for n in range(5)], "policy": POLICY}
        for path in ("extract", "import"):
            fake = FakeOpenAI(lambda user: status_error(openai.BadRequestError, 400))
            with self.assertLogs("api.memory_routes", "ERROR"):
                self.assert_error(await self.post(path, body, fake), 503, "not_configured")
            self.assertEqual(len(fake.calls), 3)

    async def test_a_long_tool_message_does_not_count(self):
        """It is never sent, so it must not make a conversation too large for ever."""
        fake = quoting("I like tea")
        chat = conversation(message("I like tea"), message("word " * 60_000, "tool", "m-2"), message("Nice", "assistant", "m-3"))
        response = await self.post("import", {"records": [chat], "policy": POLICY}, fake)
        self.assertEqual((response.status_code, len(fake.calls)), (200, 1), response.text[:200])

    async def test_a_setting_the_model_refuses_is_a_setup_problem(self):
        def refused(**details):
            return openai.BadRequestError("SECRET", response=httpx.Response(400, request=REQUEST), body=details)

        bodies = {
            "capture": {"chat_id": "7", "message": message("I moved to Lisbon in March."), "switch": {"enabled": True}, "policy": POLICY},
            "extract": extract_body(), "summarise": {"turns": [{"turn_id": "1", "role": "user", "text": "Hi"}], "may_leave": True},
        }
        for path, body in bodies.items():
            for details, status, code in (({"param": "temperature"}, 503, "not_configured"), ({"code": "unsupported_parameter"}, 503, "not_configured"),
                                          ({"param": "messages"}, 502, "invalid_output"), ({}, 502, "invalid_output")):
                with self.subTest(path=path, details=details):
                    self.assert_error(await self.post(path, body, FakeOpenAI(lambda user: refused(**details))), status, code)

    async def test_a_caller_that_leaves_while_sending_is_not_a_crash(self):
        async def receive():
            return {"type": "http.disconnect"}

        sent = []

        async def send(event):
            sent.append(event)

        scope = {"type": "http", "method": "POST", "path": "/memory/rank", "raw_path": b"/memory/rank", "query_string": b"", "root_path": "",
                 "scheme": "http", "http_version": "1.1", "server": ("s", 80), "client": ("c", 1), "headers": [(b"authorization", f"Bearer {KEY}".encode())]}
        await main.app(scope, receive, send)
        self.assertEqual(sent[0]["status"], 499)


    async def test_a_damaged_key_is_not_an_outage(self):
        for key in ("sk-fake\n", " ", "sk-f\u00e4ke"):
            with mock.patch.object(os, "environ", {**os.environ, "OPENAI_API_KEY": key}):
                self.assert_error(await self.post("extract", extract_body(), quoting()), 503, "not_configured")

    async def test_rank_says_when_the_key_is_wrong(self):
        items = [{"key": k, "text": k, "may_leave": True} for k in "ab"]
        fake = FakeOpenAI(lambda user: status_error(openai.AuthenticationError, 401))
        self.assertEqual((await self.post("rank", {"question": "?", "items": items}, fake)).json()["fallback"], "not_configured")

    async def test_the_log_names_the_wrong_setting_but_not_its_value(self):
        with mock.patch.dict(os.environ, {"MEMORY_RERANK_TOP": "SECRET"}), self.assertLogs("api", "ERROR") as logs:
            await self.post("rank", {"question": "?", "items": []})
        self.assertIn("MEMORY_RERANK_TOP", logs.output[0])
        self.assertNotIn("SECRET", logs.output[0])

    async def test_a_summary_names_the_turns_that_were_cut(self):
        turns = [{"turn_id": "1", "role": "user", "text": "Short"}, {"turn_id": "2", "role": "assistant", "text": "word " * 20_000}]
        result = (await self.post("summarise", {"turns": turns, "may_leave": True}, FakeOpenAI(lambda user: {"summary": "ok"}))).json()
        self.assertEqual((result["turn_ids"], result["cut_turn_ids"]), (["1", "2"], ["2"]))


if __name__ == "__main__":
    unittest.main()
