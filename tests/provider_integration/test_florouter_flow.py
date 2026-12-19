"""T8 (R-D1, "FloRouter picks, multimodal runs"): the two halves fitted together, offline.

The backend's side is played by ``FakeFloBrain``, which follows the proposed T8.2 flow
written in docs/provider-integration/technical-design.md ("FloRouter /v1/route/suggest
contract", steps 1-5). The FloRouter side is the real FloRouter app from this repository
with its shipped pool, policy and score table. The multimodal side is the real
/provider/invoke route with the live token checker, the credential reader and the real
OpenAI adapter, talking to a simulated backend and a recorded OpenAI transport.

Needs FloRouter's packages (PyYAML) next to this service's (PyJWT, cryptography, openai);
skipped where they are not installed together. Synthetic keys and tokens only; no network.
"""

import json
import shutil
import tempfile
import unittest
import uuid
from datetime import datetime, timezone
from pathlib import Path

import httpx
from fastapi import FastAPI

try:
    import yaml
    from florouter.app import create_app as create_florouter
    from florouter.settings import Settings as FloRouterSettings
except ImportError:  # FloRouter's packages are not installed in this environment
    yaml = None

from api.provider_routes import LiveRoute, create_router
from services.provider_integration import LOCAL_LIMIT_PROFILE, Operation, Target
from services.provider_integration.adapters.openai import OpenAIAdapter
from services.provider_integration.config import ModuleConfig
from services.provider_integration.handler import Handler
from services.provider_integration.live.reader import BackendCredentialReader
from services.provider_integration.live.verifier import JwksClient, JwtContextVerifier
from services.provider_integration.orchestrator import Orchestrator

from fakes import SYNTHETIC_DESTINATION, make_provider_config, network_guard_patchers
from live_fixtures import NOW, PROVIDER_KEY, SERVICE_SECRET, Clock, FakeBackend, SigningKey, settings, wall
from test_openai_adapter import Recorder, chat_response

REPO = Path(__file__).resolve().parents[2]
FLOROUTER_KEY = "test-florouter-app-key-redacted"
LUNA, TERRA = "gpt-6-luna", "gpt-6.1-terra"
APPROVED = {Target(Operation.GENERATE_TEXT, LUNA), Target(Operation.GENERATE_TEXT, TERRA)}
_patches = []


def setUpModule():
    for patcher in network_guard_patchers():
        patcher.start()
        _patches.append(patcher)


def tearDownModule():
    while _patches:
        _patches.pop().stop()


def generate(model):
    return {"operation": "generate_text", "model": model}


def score_row(model, pass_rate, cost, task="summarise", difficulty="easy"):
    """A synthetic FloBench result, measured now, that clears the shipped quality bar when pass_rate does."""
    return {"task_type": task, "difficulty": difficulty, "model": model, "model_version": model,
            "pass_rate": pass_rate, "n_items": 16, "cost_per_request_usd": cost, "latency_p50_ms": 900,
            "latency_p95_ms": 2000, "grader": "test", "tested_at": datetime.now(timezone.utc).isoformat()}


class FloRouterRig:
    """The real FloRouter app on a copy of its shipped config, with every outgoing call recorded."""

    def __init__(self, extra_pool=(), extra_scores=()):
        self.tmp = Path(tempfile.mkdtemp(prefix="florouter-flow-"))
        config_dir = self.tmp / "config"
        shutil.copytree(REPO / "florouter" / "config", config_dir)
        if extra_pool:
            pool = yaml.safe_load((config_dir / "pool.yaml").read_text(encoding="utf-8"))
            pool["models"].extend(extra_pool)
            (config_dir / "pool.yaml").write_text(yaml.safe_dump(pool, sort_keys=False), encoding="utf-8")
        table = json.loads((REPO / "florouter" / "data" / "score_table.json").read_text(encoding="utf-8"))
        table["rows"] = table["rows"] + list(extra_scores)
        scores = self.tmp / "scores.json"
        scores.write_text(json.dumps(table), encoding="utf-8")
        self.outgoing = []
        self.app = create_florouter(
            FloRouterSettings(config_dir=config_dir, data_dir=self.tmp / "data", litellm_base_url="http://litellm.test",
                              litellm_api_key="test-litellm-key-redacted", upstream_key_mode="service",
                              app_keys={FLOROUTER_KEY: "flobrain"}, score_table_source=str(scores),
                              config_check_seconds=0),
            transport=httpx.MockTransport(self._upstream),
        )

    def _upstream(self, request):
        self.outgoing.append(request)
        return httpx.Response(503, json={"error": "no upstream in this test"})

    def model_calls(self):
        return [r for r in self.outgoing if r.url.path.endswith("/chat/completions")]

    def files_text(self):
        return "".join(p.read_text(encoding="utf-8", errors="replace") for p in self.tmp.rglob("*") if p.is_file())

    def close(self):
        shutil.rmtree(self.tmp, ignore_errors=True)


class MultimodalRig:
    """The real /provider/invoke route, as in test_live_routes, with the real OpenAI adapter."""

    def __init__(self, permitted):
        self.key = SigningKey("key-1")
        self.backend = FakeBackend([self.key])
        self.backend.resolve_ok(targets=[generate(m) for m in permitted])
        self.openai = Recorder(chat_response("Synthetic answer", request_id="req_flow_1"))
        adapter = OpenAIAdapter(frozenset(APPROVED), connect_timeout_seconds=5,
                                max_response_bytes=LOCAL_LIMIT_PROFILE.max_response_body_bytes,
                                transport=self.openai.transport())
        live_settings = settings(PROVIDER_APPROVED_TARGETS=f"generate_text:{LUNA},generate_text:{TERRA}")
        jwks = JwksClient(live_settings, transport=self.backend.transport(), clock=Clock(1000.0))
        verifier = JwtContextVerifier(live_settings, jwks=jwks, wall_clock=wall(NOW))
        orchestrator = Orchestrator(
            config=ModuleConfig(limits=LOCAL_LIMIT_PROFILE,
                                providers={"openai": make_provider_config(targets=frozenset(APPROVED))}),
            reader=BackendCredentialReader(live_settings, transport=self.backend.transport()),
            adapters={"openai": adapter},
        )
        handler = Handler(verifier=verifier, orchestrator=orchestrator, limits=LOCAL_LIMIT_PROFILE)
        live = LiveRoute(handler=handler, verifier=verifier, limits=LOCAL_LIMIT_PROFILE)
        self.app = FastAPI()
        self.app.include_router(create_router(lambda: live))


class FakeFloBrain:
    """The backend's side of the proposed T8.2 flow. Not FloBrain's code: the contract it should meet."""

    DEFAULT_MODEL = LUNA

    def __init__(self, florouter_app, multimodal, permitted, florouter_key=FLOROUTER_KEY):
        self.florouter_app = florouter_app
        self.florouter_key = florouter_key
        self.multimodal = multimodal
        self.permitted = set(permitted)
        self.log = []

    async def choose(self, task_type, difficulty="easy", private=False):
        """Steps 1-4: ask FloRouter with the task label only, keep the first eligible permitted OpenAI model."""
        body = {"task_type": task_type, "difficulty": difficulty}
        if private:
            body["metadata"] = {"private": True}
        try:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=self.florouter_app),
                                         base_url="http://florouter.test") as client:
                reply = await client.post("/v1/route/suggest", json=body,
                                          headers={"Authorization": f"Bearer {self.florouter_key}"})
        except httpx.HTTPError:
            return self._default("florouter_unreachable")
        if reply.status_code != 200:
            return self._default(f"florouter_status_{reply.status_code}")
        for suggestion in reply.json()["suggestions"]:
            name = suggestion["model"]
            # Only names that start with "openai/" are OpenAI's own models. "groq/openai/gpt-oss-120b"
            # contains "openai/" but runs at Groq, so it must never be sent with an OpenAI key.
            if not name.startswith("openai/"):
                continue
            model = name[len("openai/"):]
            if suggestion["status"] == "eligible" and model in self.permitted:
                self.log.append(("florouter_pick", model))
                return model
        return self._default("no_eligible_permitted_model")

    def _default(self, reason):
        self.log.append((reason, self.DEFAULT_MODEL))
        return self.DEFAULT_MODEL

    async def run(self, text, task_type="summarise", **kwargs):
        """Step 5: a token for exactly the chosen model, then /provider/invoke."""
        model = await self.choose(task_type, **kwargs)
        token = self.multimodal.key.token(NOW, jti=str(uuid.uuid4()), targets=[generate(model)])
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=self.multimodal.app),
                                     base_url="http://multimodal.test") as client:
            response = await client.post("/provider/invoke", json={"text": text, "generation_model": model},
                                         headers={"Authorization": f"Bearer {token}"})
        return model, token, response


@unittest.skipIf(yaml is None, "FloRouter's packages (PyYAML) are not installed in this environment")
class FloRouterToProviderFlowTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.rigs = []

    async def asyncTearDown(self):
        for rig in self.rigs:
            rig.close()

    async def flow(self, permitted=(LUNA,), **florouter_kwargs):
        florouter = FloRouterRig(**florouter_kwargs)
        self.rigs.append(florouter)
        multimodal = MultimodalRig(permitted)
        lifespan = florouter.app.router.lifespan_context(florouter.app)
        await lifespan.__aenter__()
        self.addAsyncCleanup(lifespan.__aexit__, None, None, None)
        return florouter, multimodal, FakeFloBrain(florouter.app, multimodal, permitted)

    def assert_ran_on_openai(self, multimodal, response, model):
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual((response.json()["result"], response.json()["model"]), ("Synthetic answer", model))
        [sent] = multimodal.openai.requests
        body = json.loads(sent.content)
        # The adapter's configured destination (synthetic here), never an address from the request.
        self.assertTrue(str(sent.url).startswith(SYNTHETIC_DESTINATION.rstrip("/")), str(sent.url))
        self.assertEqual((body["model"], body["reasoning_effort"]), (model, "none"))
        self.assertEqual(sent.headers["authorization"], f"Bearer {PROVIDER_KEY}")
        for secret in (PROVIDER_KEY, SERVICE_SECRET):
            self.assertNotIn(secret, response.text)

    async def test_today_luna_is_unscored_so_the_backend_uses_its_logged_default(self):
        florouter, multimodal, flobrain = await self.flow()
        model, _, response = await flobrain.run("Summarise this synthetic note.")
        self.assertEqual(model, LUNA)
        self.assertEqual(flobrain.log, [("no_eligible_permitted_model", LUNA)])
        self.assert_ran_on_openai(multimodal, response, LUNA)
        # FloRouter labelled nothing and called no model: task_type was sent, the text never was.
        self.assertEqual(florouter.model_calls(), [])
        self.assertNotIn("Summarise this synthetic note.", florouter.files_text())

    async def test_once_luna_is_scored_florouter_picks_it(self):
        florouter, multimodal, flobrain = await self.flow(extra_scores=[score_row(f"openai/{LUNA}", 0.95, 0.0001)])
        model, _, response = await flobrain.run("Summarise this synthetic note.")
        self.assertEqual(flobrain.log, [("florouter_pick", LUNA)])
        self.assert_ran_on_openai(multimodal, response, LUNA)
        self.assertEqual(florouter.model_calls(), [])

    async def test_groq_models_named_openai_are_never_sent_an_openai_key(self):
        # Even if the credential also permitted a model called gpt-oss-120b, Groq's
        # "groq/openai/gpt-oss-120b" is not an OpenAI model and must be skipped.
        florouter, multimodal, flobrain = await self.flow(permitted=(LUNA, "gpt-oss-120b", "gpt-oss-20b"))
        model = await flobrain.choose("summarise")
        self.assertFalse(model.startswith(("groq", "openai/")), model)
        self.assertEqual(model, LUNA)

    async def test_a_second_openai_model_is_used_only_when_the_credential_permits_it(self):
        pool = [{"name": f"openai/{TERRA}", "tags": ["vision"], "context_window": 1050000}]
        scores = [score_row(f"openai/{TERRA}", 0.97, 0.00005), score_row(f"openai/{LUNA}", 0.95, 0.0001)]
        with self.subTest(permitted="luna only"):
            _, multimodal, flobrain = await self.flow(permitted=(LUNA,), extra_pool=pool, extra_scores=scores)
            model, _, response = await flobrain.run("Summarise this synthetic note.")
            self.assertEqual(flobrain.log, [("florouter_pick", LUNA)])
            self.assert_ran_on_openai(multimodal, response, LUNA)
        with self.subTest(permitted="both"):
            _, multimodal, flobrain = await self.flow(permitted=(LUNA, TERRA), extra_pool=pool, extra_scores=scores)
            model, _, response = await flobrain.run("Summarise this synthetic note.")
            self.assertEqual(flobrain.log, [("florouter_pick", TERRA)])
            self.assert_ran_on_openai(multimodal, response, TERRA)

    async def test_the_token_pins_the_pick_so_it_cannot_be_swapped_afterwards(self):
        _, multimodal, flobrain = await self.flow(permitted=(LUNA, TERRA))
        model = await flobrain.choose("summarise")
        other = TERRA if model == LUNA else LUNA

        async def invoke(targets, requested):
            token = multimodal.key.token(NOW, jti=str(uuid.uuid4()), targets=targets)
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=multimodal.app),
                                         base_url="http://multimodal.test") as client:
                return await client.post("/provider/invoke", json={"text": "Hi", "generation_model": requested},
                                         headers={"Authorization": f"Bearer {token}"})

        # A token for exactly the pick (step 5): asking for another model is refused before any call.
        response = await invoke([generate(model)], other)
        self.assertEqual(response.status_code, 403, response.text)
        self.assertEqual(multimodal.openai.requests, [])
        # Why "exactly one target" is the backend's job: a token naming both models lets the
        # swap through, and this service cannot tell the token was wider than FloRouter's pick.
        response = await invoke([generate(LUNA), generate(TERRA)], other)
        self.assertEqual(response.status_code, 200, response.text)

    async def test_florouter_down_or_refusing_falls_back_to_the_default_without_a_chat_route(self):
        florouter, multimodal, flobrain = await self.flow()

        async def refuse(scope, receive, send):
            raise httpx.ConnectError("FloRouter is down")

        flobrain.florouter_app = refuse
        model, _, response = await flobrain.run("Summarise this synthetic note.")
        self.assertEqual(flobrain.log, [("florouter_unreachable", LUNA)])
        self.assert_ran_on_openai(multimodal, response, LUNA)

        _, multimodal, _ = await self.flow()
        wrong_key = FakeFloBrain(florouter.app, multimodal, (LUNA,), florouter_key="test-wrong-florouter-key-redacted")
        model, _, response = await wrong_key.run("Summarise this synthetic note.")
        self.assertEqual(wrong_key.log, [("florouter_status_401", LUNA)])
        self.assert_ran_on_openai(multimodal, response, LUNA)
        self.assertEqual(florouter.model_calls(), [])

    async def test_a_private_request_gets_no_florouter_pick_today(self):
        florouter, _, flobrain = await self.flow(extra_scores=[score_row(f"openai/{LUNA}", 0.95, 0.0001)])
        model = await flobrain.choose("summarise", private=True)
        # Every pool model is blocked for private requests (none is tagged local). Whether a private
        # request may use the customer's OpenAI key at all is the backend owner's decision (open).
        self.assertEqual(flobrain.log, [("no_eligible_permitted_model", LUNA)])
        self.assertEqual(florouter.model_calls(), [])


if __name__ == "__main__":
    unittest.main()
