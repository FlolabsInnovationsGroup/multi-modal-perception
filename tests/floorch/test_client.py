"""What FloOrch really sends to FloRouter, seen from the HTTP request. No network."""
from __future__ import annotations

import asyncio
import json

import httpx

from floorch.client import FloRouterClient
from floorch.contracts import ModelInfo, Session, keep_local
from floorch.pipeline import handle_request

from .test_pipeline import Memory

LOCAL = ModelInfo("local", 32000, external=False, max_data_class=3)
OUTSIDE = ModelInfo("outside", 32000, max_data_class=2)


def send(model, status=200, answer=None):
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        body = answer or {"choices": [{"message": {"content": "hi"}, "finish_reason": "stop"}], "usage": {"prompt_tokens": 3}}
        return httpx.Response(status, json=body, headers={"x-florouter-model": "m/1"})

    async def go():
        client = FloRouterClient("http://florouter.test", key="app-key")
        client._http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        try:
            return await keep_local(client, model).chat([{"role": "user", "content": "hello"}], mode="eco", task_type="qa",
                                                        difficulty="easy", max_tokens=50)
        finally:
            await client.close()
    return asyncio.run(go()), seen[0]


def test_on_a_local_path_the_request_is_marked_private():
    call, body = send(LOCAL)
    assert body["metadata"] == {"app": "flobrain", "mode": "eco", "private": True, "task_type": "qa", "difficulty": "easy"}
    assert body["model"] == "auto" and call.ok and call.model == "m/1"


def test_other_requests_carry_no_private_field():
    _, body = send(OUTSIDE)
    assert "private" not in body["metadata"]


def test_every_model_call_names_the_trace_of_its_own_request():
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        seen.append((str(body["messages"]), body["metadata"].get("trace_id")))
        return httpx.Response(200, json={"choices": [{"message": {"content": "hi"}}]})

    async def go():
        client = FloRouterClient("http://florouter.test", key="app-key")
        client._http = httpx.AsyncClient(transport=httpx.MockTransport(handler))

        def ask(word):
            return handle_request(f"When is the {word} meeting planned?", Session(1, model=OUTSIDE), router=client, memory=Memory(),
                                  trace_id=f"trace-{word}")
        await asyncio.gather(ask("garage"), ask("garden"))
        await ask("office")
        await client.chat([{"role": "user", "content": "no request"}], mode="eco", task_type=None, difficulty=None, max_tokens=9)
        await client.close()
    asyncio.run(go())
    assert len(seen) >= 7, "a plan and an answer for each of the three, two of them side by side, and one call outside of them"
    for shown, trace in seen:
        assert trace == next((f"trace-{word}" for word in ("garage", "garden", "office") if word in shown), None)


def test_when_florouter_refuses_a_private_request_nothing_else_is_tried():
    refusal = {"error": {"message": "No model may serve this request."}}
    call, _ = send(LOCAL, 400, refusal)
    assert not call.ok and call.text == "" and "400" in call.error
