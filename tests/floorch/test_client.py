"""What FloOrch really sends to FloRouter, seen from the HTTP request. No network."""
from __future__ import annotations

import asyncio
import json

import httpx

from floorch.client import FloRouterClient
from floorch.contracts import ModelInfo, keep_local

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


def test_when_florouter_refuses_a_private_request_nothing_else_is_tried():
    refusal = {"error": {"message": "No model may serve this request."}}
    call, _ = send(LOCAL, 400, refusal)
    assert not call.ok and call.text == "" and "400" in call.error
