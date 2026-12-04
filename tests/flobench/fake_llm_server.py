"""A tiny OpenAI-style chat server for FloBench's end-to-end tests (no dependencies beyond
the standard library). It runs in a daemon thread on a free 127.0.0.1 port.

POST /v1/chat/completions answers every model with a canned, deterministic text
"[<model>] Simulated answer to: <start of the last user message>" plus a `usage` block, and
echoes the requested model as the response's `model`. Like any server that is not LiteLLM it
sends no `x-litellm-response-cost` header unless the model name is listed in `costs`.
GET /health returns {"status": "ok"}. Every chat request body is recorded in `requests`.
"""
from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Optional

COST_HEADER = "x-litellm-response-cost"


def canned_answer(model: str, messages: list[dict]) -> str:
    last_user = next((str(m.get("content", "")) for m in reversed(messages)
                      if isinstance(m, dict) and m.get("role") == "user"), "")
    return f"[{model}] Simulated answer to: {' '.join(last_user.split())[:60]}"


class FakeLLMServer:
    def __init__(self, costs: Optional[dict[str, float]] = None) -> None:
        self.costs = dict(costs or {})
        self.requests: list[dict[str, Any]] = []
        self._lock = threading.Lock()
        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), self._handler())
        self._httpd.daemon_threads = True
        self._thread = threading.Thread(target=self._httpd.serve_forever, name="fake-llm", daemon=True)

    @property
    def base_url(self) -> str:
        host, port = self._httpd.server_address[:2]
        return f"http://{host}:{port}"

    def start(self) -> "FakeLLMServer":
        self._thread.start()
        return self

    def stop(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()
        self._thread.join(timeout=5)

    def _handler(self) -> type[BaseHTTPRequestHandler]:
        server = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args: Any) -> None:  # keep test output quiet
                pass

            def _send(self, status: int, payload: dict, headers: Optional[dict[str, str]] = None) -> None:
                data = json.dumps(payload).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                for k, v in (headers or {}).items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self) -> None:  # noqa: N802 - http.server API
                if self.path.rstrip("/") == "/health":
                    self._send(200, {"status": "ok"})
                else:
                    self._send(404, {"error": {"message": "not found"}})

            def do_POST(self) -> None:  # noqa: N802 - http.server API
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b""
                if self.path.rstrip("/") != "/v1/chat/completions":
                    self._send(404, {"error": {"message": "not found"}})
                    return
                try:
                    body = json.loads(raw or b"{}")
                    model = str(body["model"])
                    messages = body["messages"]
                    if not isinstance(messages, list) or not messages:
                        raise ValueError("messages must be a non-empty list")
                except (ValueError, KeyError, TypeError) as exc:
                    self._send(400, {"error": {"message": f"bad request: {exc}"}})
                    return
                with server._lock:
                    server.requests.append(body)
                text = canned_answer(model, messages)
                tokens_in = sum(len(str(m.get("content", "")).split()) for m in messages if isinstance(m, dict)) + 3
                tokens_out = len(text.split())
                headers = {COST_HEADER: str(server.costs[model])} if model in server.costs else {}
                self._send(200, {
                    "id": f"chatcmpl-fake-{len(server.requests)}",
                    "object": "chat.completion",
                    "model": model,
                    "choices": [{"index": 0, "message": {"role": "assistant", "content": text},
                                 "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": tokens_in, "completion_tokens": tokens_out,
                              "total_tokens": tokens_in + tokens_out},
                }, headers)

        return Handler
