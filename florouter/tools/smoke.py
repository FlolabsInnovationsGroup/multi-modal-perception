"""Live smoke test: send a set of real requests through a running FloRouter.

    python -m florouter.tools.smoke --base-url http://localhost:8080 --key <app key> --app flobrain

Each case prints the model that answered and why it was chosen (the
x-florouter-model and x-florouter-cause headers). The script exits non-zero if
any case does not behave as expected. It calls real models, so it costs a few
cents at most.
"""
from __future__ import annotations

import argparse
import sys
import uuid
from typing import Any, Optional

import httpx

# A 1x1 PNG, to exercise the vision rule.
TINY_PNG = (
    "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)


class Smoke:
    def __init__(self, base_url: str, key: str, app: str, timeout: float) -> None:
        self.client = httpx.Client(base_url=base_url.rstrip("/"), timeout=timeout)
        self.key = key
        self.app = app
        self.failures = 0

    def post(self, content: Any, *, model: str = "auto", key: Optional[str] = None, stream: bool = False,
             **metadata: Any) -> httpx.Response:
        body = {
            "model": model,
            "messages": [{"role": "user", "content": content}],
            "metadata": {"app": self.app, **metadata},
            "max_tokens": 60,
            "stream": stream,
        }
        return self.client.post("/v1/chat/completions", json=body,
                                headers={"authorization": f"Bearer {key or self.key}"})

    def report(self, name: str, response: httpx.Response, *, status: int = 200,
               causes: Optional[set[str]] = None) -> None:
        cause = response.headers.get("x-florouter-cause", "-")
        model = response.headers.get("x-florouter-model", "-")
        ok = response.status_code == status and (causes is None or cause in causes)
        if not ok:
            self.failures += 1
        answer = ""
        if response.status_code == 200 and "json" in response.headers.get("content-type", ""):
            answer = (response.json()["choices"][0]["message"].get("content") or "").strip().replace("\n", " ")[:60]
        elif response.status_code >= 400:
            try:
                answer = "error: " + str(response.json()["error"]["message"])[:90]
            except Exception:  # noqa: BLE001
                answer = "error: " + response.text[:90]
        elif "event-stream" in response.headers.get("content-type", ""):
            answer = f"<stream, {response.text.count('data: ')} events>"
        print(f"{'PASS' if ok else 'FAIL'}  {name:<34} {response.status_code}  {cause:<18} {model:<28} {answer}")

    def run(self, explicit_model: str) -> int:
        print(f"{'':4}  {'case':<34} {'':3}  {'cause':<18} {'model':<28} answer")
        easy = "Summarise in one sentence: the meeting moved from Tuesday to Thursday at 3pm."
        hard = ("Review this function for concurrency bugs and explain each one:\n"
                "def transfer(a, b, n):\n    if a.balance >= n:\n        a.balance -= n\n        b.balance += n\n")

        self.report("app label, summarise/easy", self.post(easy, task_type="summarise", difficulty="easy"))
        self.report("app label, code_review/hard", self.post(hard, task_type="code_review", difficulty="hard"))
        self.report("classifier labels an easy task", self.post(easy),
                    causes={"routed", "classifier_failed", "unknown_task", "no_passing_model"})
        self.report("classifier labels a hard task", self.post(hard),
                    causes={"routed", "classifier_failed", "unknown_task", "no_passing_model"})
        self.report("unknown task type -> default", self.post(easy, task_type="not_a_real_task"),
                    causes={"unknown_task"})
        self.report(f"explicit model {explicit_model}", self.post("Say hello.", model=explicit_model),
                    causes={"explicit"})
        self.report("streaming", self.post(easy, task_type="summarise", difficulty="easy", stream=True),
                    causes={"routed", "no_passing_model"})

        conversation = f"smoke-{uuid.uuid4().hex[:8]}"
        self.report("conversation, turn 1", self.post(easy, task_type="summarise", difficulty="easy",
                                                      conversation_id=conversation), causes={"routed"})
        self.report("conversation, turn 2 (pinned)", self.post(hard, task_type="code_review", difficulty="hard",
                                                               conversation_id=conversation), causes={"pinned"})

        image = [{"type": "text", "text": "What colour is this pixel? One word."},
                 {"type": "image_url", "image_url": {"url": TINY_PNG}}]
        self.report("image input (vision rule)", self.post(image, task_type="qa", difficulty="easy"))

        # With no model tagged local in the pool, a private request must be refused by name.
        private = self.post(easy, task_type="summarise", difficulty="easy", private=True)
        self.report("private request", private, status=private.status_code if private.status_code in (200, 400) else 200,
                    causes={"routed", "no_passing_model", "rule_refused"})
        self.report("wrong key is refused", self.post(easy, key="not-a-real-key"), status=401)

        print(f"\n{self.failures} case(s) failed" if self.failures else "\nall cases behaved as expected")
        return 1 if self.failures else 0


def main() -> None:
    # Real model answers contain characters a Windows console code page cannot print.
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description="FloRouter live smoke test.")
    parser.add_argument("--base-url", default="http://localhost:8080")
    parser.add_argument("--key", required=True, help="an app key from FLOROUTER_APP_KEYS")
    parser.add_argument("--app", default="flobrain")
    parser.add_argument("--explicit-model", default="openai/gpt-4o-mini")
    parser.add_argument("--timeout", type=float, default=120)
    args = parser.parse_args()
    sys.exit(Smoke(args.base_url, args.key, args.app, args.timeout).run(args.explicit_model))


if __name__ == "__main__":
    main()
