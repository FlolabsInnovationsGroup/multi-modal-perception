"""Opt-in MiniCPM bridge: real multimodal route -> real FloRouter -> fake LiteLLM.

All keys, images and answers are synthetic. No external network, GPU or model.
Run: python -m unittest discover -s tests -p 'test_minicpm_bridge.py'
"""
from __future__ import annotations

import base64
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import httpx

from fastapi import FastAPI
from api import minicpm_route
from api.service_auth import ServiceKeyMiddleware
from florouter.app import create_app as create_florouter
from florouter.settings import Settings as FloRouterSettings
from services.minicpm_florouter import (
    MODEL_ALIAS, STOP_TOKEN_IDS, MiniCPMClient,
)

ROOT = Path(__file__).resolve().parents[2]
SERVICE_KEY = "test-multimodal-service-key-abcdef123456789"
ROUTER_KEY = "test-flo-router-app-key-abcdefgh123456789"
PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"synthetic-png-payload"
IMAGE = "data:image/png;base64," + base64.b64encode(PNG_BYTES).decode("ascii")


def upstream_response(text="An image of a bicycle.", *, model=MODEL_ALIAS):
    return httpx.Response(200, headers={"x-litellm-model-group": model}, json={
        "id": "chatcmpl-synthetic", "object": "chat.completion", "model": "openbmb/MiniCPM-V-4.6",
        "choices": [{"index": 0, "message": {"role": "assistant", "content": text}, "finish_reason": "stop"}],
    })


class BridgeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tempdir = tempfile.TemporaryDirectory(prefix="minicpm-bridge-test-")
        self.addCleanup(self.tempdir.cleanup)
        self.outgoing = []
        self.behavior = lambda request: upstream_response()

        async def proxy(request):
            self.outgoing.append(request)
            return self.behavior(request)

        self.florouter = create_florouter(
            FloRouterSettings(
                config_dir=ROOT / "florouter" / "config",
                data_dir=Path(self.tempdir.name),
                litellm_base_url="http://litellm.test", litellm_api_key="test-litellm-master-key-redacted",
                upstream_key_mode="service", app_keys={ROUTER_KEY: "multimodal"},
                score_table_source=str(ROOT / "florouter" / "data" / "score_table.json"),
                config_check_seconds=0,
            ),
            transport=httpx.MockTransport(proxy),
        )
        self.florouter_state = self.florouter.state.florouter
        self.florouter_lifespan = self.florouter.router.lifespan_context(self.florouter)
        await self.florouter_lifespan.__aenter__()
        # FloRouter checks LiteLLM readiness at startup; only measure inference calls.
        self.outgoing.clear()
        self.addAsyncCleanup(self.florouter_lifespan.__aexit__, None, None, None)
        self.multimodal = FastAPI()
        self.multimodal.add_middleware(ServiceKeyMiddleware)
        self.multimodal.include_router(minicpm_route.router)
        self.enterContext(mock.patch.dict(os.environ, {
            "MULTIMODAL_API_KEY": SERVICE_KEY,
            "FLOROUTER_BASE_URL": "https://florouter.test",
            "FLOROUTER_APP_KEY": ROUTER_KEY,
            "FLOROUTER_APP_NAME": "multimodal",
        }))
        real_client = MiniCPMClient
        self.enterContext(mock.patch.object(
            minicpm_route, "MiniCPMClient",
            side_effect=lambda settings: real_client(settings, transport=httpx.ASGITransport(app=self.florouter)),
        ))

    async def send(self, body, *, authorization=True):
        headers = {"authorization": f"Bearer {SERVICE_KEY}"} if authorization else {}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=self.multimodal),
                                     base_url="http://multimodal.test") as client:
            return await client.post("/minicpm/invoke", json=body, headers=headers)

    def model_calls(self):
        return [r for r in self.outgoing if r.url.path.endswith("/chat/completions")]

    def assert_payload(self, *, image=False):
        calls = self.model_calls()
        self.assertEqual(len(calls), 1)
        sent = calls[0]
        body = json.loads(sent.content)
        self.assertEqual(body["model"], MODEL_ALIAS)
        self.assertEqual(body["metadata"], {"app": "multimodal", "private": False})
        self.assertEqual(body["stop_token_ids"], list(STOP_TOKEN_IDS))
        self.assertEqual(body["stream"], False)
        self.assertNotIn("fallbacks", body)
        self.assertEqual(sent.headers.get("authorization"), "Bearer test-litellm-master-key-redacted")
        self.assertEqual(isinstance(body["messages"][0]["content"], list), image)
        return body

    async def test_text_through_both_real_apps(self):
        response = await self.send({"text": "Describe MiniCPM's purpose."})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json(), {"result": "An image of a bicycle.",
                                           "model": MODEL_ALIAS, "file_type": "text"})
        self.assertEqual(self.assert_payload()["messages"][0]["content"], "Describe MiniCPM's purpose.")

    async def test_image_and_text_preserved_end_to_end(self):
        response = await self.send({"text": "Describe this picture.", "image_data_url": IMAGE})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["file_type"], "image")
        parts = self.assert_payload(image=True)["messages"][0]["content"]
        self.assertEqual(parts[0], {"type": "text", "text": "Describe this picture."})
        self.assertEqual(parts[1], {"type": "image_url", "image_url": {"url": IMAGE}})

    async def test_main_app_includes_new_route(self):
        self.assertIn("app.include_router(minicpm_route.router", (ROOT / "main.py").read_text())

    async def test_minicpm_in_florouter_model_list(self):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=self.florouter),
                                     base_url="https://florouter.test") as client:
            resp = await client.get("/v1/models", headers={"authorization": f"Bearer {ROUTER_KEY}"})
        self.assertEqual(resp.status_code, 200)
        self.assertIn(MODEL_ALIAS, [x["id"] for x in resp.json()["data"]])

    async def test_private_request_refused_before_upstream_call(self):
        response = await self.send({"text": "Private content", "private": True})
        self.assertEqual((response.status_code, response.json()),
                         (502, {"error_code": "minicpm_upstream_rejected"}))
        self.assertEqual(self.model_calls(), [])

    async def test_unauthorized_denied_before_request(self):
        response = await self.send({"text": "Hi"}, authorization=False)
        self.assertEqual(response.status_code, 401)
        self.assertEqual(self.model_calls(), [])

    async def test_malformed_or_unsafe_content_never_forwards(self):
        cases = [
            {"text": "Hi", "image_data_url": "https://example.com/private.png"},
            {"text": "Hi", "image_data_url": "data:image/png;base64,AAAA"},
            {"text": "Hi", "image_data_url": "data:image/svg+xml;base64,PHN2Zz4="},
            {"text": "Hi", "fallbacks": ["openai/gpt-6-luna"]},
            {"text": "Hi", "private": "false"},
            {"text": "Hi", "max_tokens": 99999},
            {"text": "  "},
            {"text": "Hi", "model": "openai/gpt-6-luna"},
        ]
        for body in cases:
            with self.subTest(body=body):
                response = await self.send(body)
                self.assertEqual(response.status_code, 422, response.text)
        self.assertEqual(self.model_calls(), [])

    async def test_deeply_nested_json_is_422_not_500(self):
        body = b'{"text": ' + b"[" * 100_000 + b"]" * 100_000 + b"}"
        headers = {"authorization": f"Bearer {SERVICE_KEY}", "content-type": "application/json"}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=self.multimodal),
                                     base_url="http://multimodal.test") as client:
            response = await client.post("/minicpm/invoke", content=body, headers=headers)
        self.assertEqual(response.status_code, 422, response.text)
        self.assertEqual(response.json(), {"error_code": "invalid_request"})
        self.assertEqual(self.model_calls(), [])

    async def test_oversized_body_rejected(self):
        response = await self.send({"text": "Hi", "image_data_url": "A" * (7 * 1024 * 1024)})
        self.assertEqual(response.status_code, 413)
        self.assertEqual(self.model_calls(), [])

    async def test_public_http_target_refused_before_call(self):
        with mock.patch.dict(os.environ, {"FLOROUTER_BASE_URL": "http://public.example.test"}):
            response = await self.send({"text": "Hi"})
        self.assertEqual(response.status_code, 503)
        self.assertEqual(self.model_calls(), [])

    async def test_missing_florouter_settings_fails_closed(self):
        with mock.patch.dict(os.environ, {"FLOROUTER_APP_KEY": ""}):
            response = await self.send({"text": "Hi"})
        self.assertEqual(response.status_code, 503)
        self.assertEqual(self.model_calls(), [])

    async def test_upstream_status_and_malformed_response_are_safe(self):
        for behavior, expected in [
            (lambda _: httpx.Response(503, content=b"SECRET-PROVIDER-KEY"), "minicpm_upstream_rejected"),
            (lambda _: httpx.Response(200, json={"model": "openai/gpt-6-luna", "choices": [{"message": {"content": "wrong model"}}]}), "minicpm_model_mismatch"),
            (lambda _: httpx.Response(200, headers={"x-litellm-model-group": MODEL_ALIAS},
                                      json={"choices": []}), "minicpm_invalid_response"),
        ]:
            self.behavior = behavior
            response = await self.send({"text": "Hi"})
            self.assertEqual(response.status_code, 502)
            self.assertEqual(response.json(), {"error_code": expected})
            self.assertNotIn("SECRET", response.text)

    async def test_oversized_and_blank_upstream_completions(self):
        for behavior in [
            lambda _: upstream_response(text="x" * (2 * 1024 * 1024)),
            lambda _: upstream_response(text="  "),
        ]:
            self.behavior = behavior
            result = await self.send({"text": "Hi"})
            self.assertEqual((result.status_code, result.json()),
                             (502, {"error_code": "minicpm_invalid_response"}))

    async def test_proxy_timeout_is_sanitized(self):
        def timeout(_):
            raise httpx.ReadTimeout("provider-secret-should-not-appear")
        self.behavior = timeout
        response = await self.send({"text": "Hi"})
        self.assertEqual(response.status_code, 502)  # FloRouter itself returns a safe 502.
        self.assertEqual(response.json(), {"error_code": "minicpm_upstream_rejected"})
        self.assertNotIn("provider-secret", response.text)


if __name__ == "__main__":
    unittest.main()
