"""Smoke tests for the existing routes: /health, /process, /openAI and the API docs.

Added with the security update of 2026-11-18 (FastAPI 0.162, Starlette 1.10,
Pydantic 2.14, python-multipart 0.0.33) to prove the routes behave as before.
The OpenAI service is replaced by a fake; keys are synthetic. The service key
header is always sent, so the tests also pass where the short-term key check
is installed.

Run from the repository root:
    python -m unittest discover -s tests -p "test_legacy_routes.py"
"""

import os
import unittest
from types import SimpleNamespace
from unittest import mock

import httpx

import main
from api import openAI as openai_route
from api import process as process_route
from services.openai_service import TokenUsage, UltraFastOpenAIService

TOKEN_FIELDS = ("total_tokens", "prompt_tokens", "completion_tokens")
KEY = "test-service-key-redacted-0123456789abcdef"
AUDIO = b"RIFF-synthetic" * 200_000  # about 2.8 MB, larger than the framework's 1 MiB spool size


class FakeService:
    def __init__(self):
        self.calls = []

    async def generate_multimodal_response(self, **kwargs):
        self.calls.append(kwargs)
        return "Synthetic answer", TokenUsage(7, 5, 2)


class LegacyRouteTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.fake = FakeService()
        for patcher in (mock.patch.dict(os.environ, {"MULTIMODAL_API_KEY": KEY}),
                        mock.patch.object(process_route, "get_ultra_fast_service", return_value=self.fake),
                        mock.patch.object(openai_route, "get_ultra_fast_service", return_value=self.fake)):
            patcher.start()
            self.addCleanup(patcher.stop)

    async def request(self, method, path, **kwargs):
        transport = httpx.ASGITransport(app=main.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://service.test") as client:
            return await client.request(method, path, headers={"Authorization": f"Bearer {KEY}"}, **kwargs)

    async def test_text_audio_and_missing_input(self):
        for path in ("/process", "/openAI"):
            with self.subTest(path=path, case="text"):
                response = await self.request("POST", path, data={"text_input": "Hello"})
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(set(response.json()), {"result", "model", "file_type", *TOKEN_FIELDS})
                self.assertEqual([response.json()[name] for name in TOKEN_FIELDS], [7, 5, 2])
                self.assertEqual((response.json()["result"], response.json()["file_type"]), ("Synthetic answer", "text"))
            with self.subTest(path=path, case="text and audio"):
                response = await self.request("POST", path, data={"text_input": "Summarize"},
                                              files={"audio_file": ("a.wav", AUDIO, "audio/wav")})
                self.assertEqual((response.status_code, response.json()["file_type"]), (200, "audio"), response.text)
                self.assertEqual([response.json()[name] for name in TOKEN_FIELDS], [7, 5, 2])
                self.assertEqual(self.fake.calls[-1]["audio_bytes"], AUDIO)
                self.assertEqual(self.fake.calls[-1]["audio_filename"], "a.wav")
            with self.subTest(path=path, case="audio only"):
                response = await self.request("POST", path, files={"audio_file": ("b.mp3", b"ID3-synthetic", "audio/mpeg")})
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(self.fake.calls[-1]["text_input"], "reply to the audio")
            with self.subTest(path=path, case="missing input"):
                response = await self.request("POST", path, data={})
                self.assertEqual(response.status_code, 422, response.text)
                accepted = "text_input, audio_file or image_files" if path == "/process" else "text_input or audio_file"
                self.assertEqual(response.json()["detail"], f"Provide at least one of {accepted}.")

    async def test_token_counts_are_what_openai_reported(self):
        """Through the real service: its counts on a new answer, 0 when nothing was used."""
        create = mock.AsyncMock(return_value=SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content="Synthetic answer"))],
            usage=SimpleNamespace(total_tokens=123, prompt_tokens=100, completion_tokens=23)))
        with mock.patch.dict(os.environ, {"OPENAI_API_KEY": "test-provider-key-redacted"}):
            service = UltraFastOpenAIService()
        service._client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
        for path, route in (("/process", process_route), ("/openAI", openai_route)):
            with mock.patch.object(route, "get_ultra_fast_service", return_value=service):
                async def tokens(text, answer="Synthetic answer"):
                    response = await self.request("POST", path, data={"text_input": text})
                    self.assertEqual(response.status_code, 200, response.text)
                    self.assertTrue(response.json()["result"].startswith(answer), response.text)
                    return [response.json()[name] for name in TOKEN_FIELDS]

                with self.subTest(path=path, case="new answer"):
                    self.assertEqual(await tokens(f"Hello {path}"), [123, 100, 23])
                with self.subTest(path=path, case="answer from the cache"):
                    self.assertEqual(await tokens(f"Hello {path}"), [0, 0, 0])
                with self.subTest(path=path, case="OpenAI failed"):
                    create.side_effect = RuntimeError("synthetic")
                    self.assertEqual(await tokens(f"Fail {path}", "Perception system temporarily unavailable."), [0, 0, 0])
                    create.side_effect = None
                with self.subTest(path=path, case="OpenAI reported no usage"):
                    with mock.patch.object(create.return_value, "usage", None):
                        self.assertEqual(await tokens(f"No usage {path}"), [0, 0, 0])

    async def test_health_docs_and_openapi(self):
        self.assertEqual((await self.request("GET", "/health")).json(), {"status": "healthy"})
        spec = await self.request("GET", "/openapi.json")
        self.assertEqual(spec.status_code, 200)
        self.assertTrue({"/health", "/process", "/openAI"} <= set(spec.json()["paths"]))
        self.assertEqual((await self.request("GET", "/docs")).status_code, 200)


if __name__ == "__main__":
    unittest.main()
