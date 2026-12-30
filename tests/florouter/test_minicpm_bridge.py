"""Opt-in MiniCPM bridge: real multimodal route -> real FloRouter -> fake LiteLLM.

All keys, images and answers are synthetic. No external network, GPU or model.
Run: python -m pytest tests/florouter/test_minicpm_bridge.py -q
"""
from __future__ import annotations

import asyncio
import base64
import importlib.util
import json
import os
import re
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import httpx
import yaml

from fastapi import FastAPI
from api import minicpm_route
from api.service_auth import ServiceKeyMiddleware
from florouter.app import create_app as create_florouter
from florouter.settings import Settings as FloRouterSettings
from services import minicpm_florouter
from services.minicpm_florouter import (
    MODEL_ALIAS, STOP_TOKEN_IDS, MiniCPMClient, MiniCPMError, MiniCPMLimits,
)

ROOT = Path(__file__).resolve().parents[2]
SERVICE_KEY = "test-multimodal-service-key-abcdef123456789"
ROUTER_KEY = "test-flo-router-app-key-abcdefgh123456789"
PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"synthetic-png-payload"
IMAGE = "data:image/png;base64," + base64.b64encode(PNG_BYTES).decode("ascii")


POOL = ROOT / "florouter" / "config" / "pool.yaml"
LITELLM_CONFIG = ROOT / "deploy" / "florouter" / "litellm.config.yaml"


def switched_on(path):
    """The file as it is once the lines between the minicpm marks are uncommented."""
    text = path.read_text(encoding="utf-8")
    block = re.compile(r"(?<=# >>> minicpm\n).*?(?=^ *# <<< minicpm$)", re.DOTALL | re.MULTILINE)
    assert len(block.findall(text)) == 1, path
    return block.sub(lambda m: re.sub(r"(?m)^( *)# ", r"\1", m.group(0)), text)


def upstream_response(text="An image of a bicycle.", *, model=MODEL_ALIAS):
    return httpx.Response(200, headers={"x-litellm-model-group": model}, json={
        "id": "chatcmpl-synthetic", "object": "chat.completion", "model": "openbmb/MiniCPM-V-4.6",
        "usage": {"prompt_tokens": 9, "completion_tokens": 4, "total_tokens": 13},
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

        config_dir = Path(self.tempdir.name) / "config"
        shutil.copytree(ROOT / "florouter" / "config", config_dir)
        (config_dir / "pool.yaml").write_text(switched_on(POOL), encoding="utf-8")
        self.enterContext(mock.patch.object(minicpm_route, "limits", MiniCPMLimits()))
        self.florouter = create_florouter(
            FloRouterSettings(
                config_dir=config_dir,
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
                                           "model": MODEL_ALIAS, "file_type": "text",
                                           "total_tokens": 13, "prompt_tokens": 9, "completion_tokens": 4})
        self.assertEqual(self.assert_payload()["messages"][0]["content"], "Describe MiniCPM's purpose.")

    async def test_image_and_text_preserved_end_to_end(self):
        response = await self.send({"text": "Describe this picture.", "image_data_url": IMAGE})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json(), {"result": "An image of a bicycle.", "model": MODEL_ALIAS, "file_type": "image",
                                           "total_tokens": 13, "prompt_tokens": 9, "completion_tokens": 4})
        parts = self.assert_payload(image=True)["messages"][0]["content"]
        self.assertEqual(parts[0], {"type": "text", "text": "Describe this picture."})
        self.assertEqual(parts[1], {"type": "image_url", "image_url": {"url": IMAGE}})

    async def test_minicpm_in_florouter_model_list(self):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=self.florouter),
                                     base_url="https://florouter.test") as client:
            resp = await client.get("/v1/models", headers={"authorization": f"Bearer {ROUTER_KEY}"})
        self.assertEqual(resp.status_code, 200)
        self.assertIn(MODEL_ALIAS, [x["id"] for x in resp.json()["data"]])

    async def test_model_without_a_server_cannot_be_chosen(self):
        """Both entries are off, or both are on: a listed model always has a place to go."""
        listed = MODEL_ALIAS in [m["name"] for m in yaml.safe_load(POOL.read_text(encoding="utf-8"))["models"]]
        served = MODEL_ALIAS in [m["model_name"] for m in yaml.safe_load(LITELLM_CONFIG.read_text(encoding="utf-8"))["model_list"]]
        self.assertEqual(listed, served)

    async def test_litellm_entry_once_switched_on(self):
        entries = yaml.safe_load(switched_on(LITELLM_CONFIG))["model_list"]
        entry = next(m for m in entries if m["model_name"] == MODEL_ALIAS)["litellm_params"]
        self.assertEqual(entry["model"], "hosted_vllm/openbmb/MiniCPM-V-4.6")       # openai/ would send OPENAI_API_KEY
        self.assertEqual((entry["num_retries"], entry["max_retries"]), (0, 0))
        self.assertLess(entry["timeout"], minicpm_florouter.TOTAL_TIMEOUT_S)          # LiteLLM gives up first
        self.assertEqual(len(entries), len(yaml.safe_load(LITELLM_CONFIG.read_text(encoding="utf-8"))["model_list"]) + 1)

    async def test_launcher_refuses_minicpm_without_its_settings(self):
        spec = importlib.util.spec_from_file_location("run_litellm", LITELLM_CONFIG.with_name("run_litellm.py"))
        launcher = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(launcher)
        off, on = LITELLM_CONFIG.read_text(encoding="utf-8"), switched_on(LITELLM_CONFIG)
        both = {"MINICPM_BASE_URL": "https://gpu.test/v1", "MINICPM_API_KEY": "k"}
        self.assertEqual(launcher.missing_minicpm(off, {}), [])
        self.assertEqual(launcher.missing_minicpm(on, {}), ["MINICPM_BASE_URL", "MINICPM_API_KEY"])
        self.assertEqual(launcher.missing_minicpm(on, both | {"MINICPM_BASE_URL": " "}), ["MINICPM_BASE_URL"])
        self.assertEqual(launcher.missing_minicpm(on, both), [])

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
            # FloRouter then reports the model that was asked for: no proof of who answered.
            (lambda _: httpx.Response(200, json={"choices": [{"message": {"content": "who am I"}}]}), "minicpm_model_mismatch"),
            (lambda _: httpx.Response(200, headers={"x-litellm-model-group": MODEL_ALIAS},
                                      json={"model": "other/model", "choices": [{"message": {"content": "x"}}]}), "minicpm_model_mismatch"),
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

    async def test_answer_that_was_not_an_explicit_choice_or_a_redirect_is_refused(self):
        body = upstream_response().json()
        for reply, expected in [
            (httpx.Response(200, headers={"x-florouter-cause": "default", "x-florouter-model": MODEL_ALIAS}, json=body), "minicpm_model_mismatch"),
            (httpx.Response(307, headers={"location": "https://elsewhere.test/"}), "minicpm_upstream_rejected"),
        ]:
            seen = []
            client = MiniCPMClient(minicpm_florouter.MiniCPMSettings.from_env(os.environ),
                                   transport=httpx.MockTransport(lambda request: seen.append(request) or reply))
            with self.assertRaises(MiniCPMError) as caught:
                await client.generate(text="Hi")
            self.assertEqual((caught.exception.code, len(seen)), (expected, 1))

    async def test_slow_and_busy_upstream_have_their_own_errors(self):
        for status, expected in [(408, (504, "minicpm_timeout")), (504, (504, "minicpm_timeout")), (429, (429, "minicpm_busy"))]:
            self.behavior = lambda _: httpx.Response(status, json={"error": {"message": "x"}})
            response = await self.send({"text": "Hi"})
            self.assertEqual((response.status_code, response.json()["error_code"]), expected)

    async def test_total_time_is_limited(self):
        async def never(_):
            await asyncio.sleep(30)
        client = MiniCPMClient(minicpm_florouter.MiniCPMSettings.from_env(os.environ), transport=httpx.MockTransport(never))
        with mock.patch.object(minicpm_florouter, "TOTAL_TIMEOUT_S", 0.05), self.assertRaises(MiniCPMError) as caught:
            await client.generate(text="Hi")
        self.assertEqual((caught.exception.code, caught.exception.status), ("minicpm_timeout", 504))

    async def test_answer_without_usage_counts_no_tokens(self):
        body = upstream_response().json()
        names = ("total_tokens", "prompt_tokens", "completion_tokens")
        for usage, expected in [
            (None, (0, 0, 0)), ("13", (0, 0, 0)), ({}, (0, 0, 0)), (dict.fromkeys(names, True), (0, 0, 0)),
            (dict.fromkeys(names, -1), (0, 0, 0)), ({"total_tokens": 13}, (13, 0, 0)),
        ]:
            with self.subTest(usage=usage):
                self.behavior = lambda _: httpx.Response(200, headers={"x-litellm-model-group": MODEL_ALIAS}, json=body | {"usage": usage})
                response = await self.send({"text": "Hi"})
                self.assertEqual((response.status_code, *(response.json()[n] for n in names)), (200, *expected))

    async def test_too_many_requests_are_refused_before_the_model(self):
        with mock.patch.dict(os.environ, {"MINICPM_MAX_PER_MINUTE": "2"}):
            codes = [(await self.send({"text": "Hi"})).status_code for _ in range(3)]
        self.assertEqual(codes, [200, 200, 429])
        self.assertEqual(len(self.model_calls()), 2)

    async def test_limits(self):
        now = [0.0]
        limits = MiniCPMLimits(clock=lambda: now[0])
        env = {"MINICPM_MAX_PARALLEL": "1", "MINICPM_MAX_PER_MINUTE": "3"}

        def refused(env=env):
            try:
                with limits.slot(env):
                    return None
            except MiniCPMError as exc:
                return exc.code
        with limits.slot(env):
            self.assertEqual(refused(), "minicpm_busy")                  # one at once
        with self.assertRaises(ValueError), limits.slot(env):
            raise ValueError                                             # a failed request frees its place
        self.assertEqual([refused(), refused()], [None, "minicpm_busy"])     # three a minute
        now[0] = 60.0
        self.assertIsNone(refused())
        for bad in ("0", "-1", "many", "1.5"):
            self.assertEqual(refused(env | {"MINICPM_MAX_PARALLEL": bad}), "minicpm_not_configured")

    async def test_proxy_timeout_is_sanitized(self):
        def timeout(_):
            raise httpx.ReadTimeout("provider-secret-should-not-appear")
        self.behavior = timeout
        response = await self.send({"text": "Hi"})
        self.assertEqual(response.status_code, 504)  # FloRouter answers with a safe 504.
        self.assertEqual(response.json(), {"error_code": "minicpm_timeout"})
        self.assertNotIn("provider-secret", response.text)


if __name__ == "__main__":
    unittest.main()
