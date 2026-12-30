"""Small stand-ins for the Super-Agent tests: a Registry and Gateway, a model, an embedder, a
memory port and a clock. No network, no provider, nothing random."""
from __future__ import annotations

import asyncio
import hashlib
import json
import sys
from dataclasses import replace
from pathlib import Path
from typing import Any, Callable, Optional

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from floorch.client import CallResult  # noqa: E402
from floorch.contracts import (  # noqa: E402
    D0, D1, D2, BuddyManifest, BuddyOffer, ChatRef, ContextItem, ContextPackage, Envelope, FileRef, Intent,
    InterfaceSpec, ModelInfo, RequestState, Requirement, Session, ToolSpec, Turn,
)
from floorch.settings import DEFAULTS, Settings  # noqa: E402
from floorch.textutil import content_stems  # noqa: E402

STOP = DEFAULTS.retrieval.stopwords
DIMS = 64


def run(coro):
    return asyncio.run(coro)


def settings_with(**superagent) -> Settings:
    return replace(DEFAULTS, superagent=replace(DEFAULTS.superagent, **superagent))


class FakeClock:
    def __init__(self, now: float = 100.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


def state(max_hops: int = 3, deadline: Optional[float] = None, clock: Optional[Callable[[], float]] = None,
          used: int = 0) -> RequestState:
    made = RequestState(request_id="req-1", trace_id="trace-1", max_hops=max_hops, deadline=deadline,
                        clock=clock or FakeClock())
    made.used = used
    return made


def session(reader: str = "main_chat", *, role: str = "member", pinned: Optional[str] = None,
            model: Optional[ModelInfo] = None, chat: Optional[ChatRef] = None, user_id: Optional[int] = 1) -> Session:
    return Session(user_id=user_id, org="org-1", reader=reader, platform_role=role, team_roles={"t-eng": "member"},
                   plan_id="pro", room_id=7 if reader == "room_bot" else None, chat=chat, pinned_buddy=pinned,
                   model=model or ModelInfo("fake-standard", 32000, external=True, max_data_class=D2))


def class_a(buddy_id: str, examples: tuple[str, ...] = (), *, ceiling: int = D1, audiences=("member",),
            requires: tuple[Requirement, ...] = (), on_failure: str = "abstain", memory_read=(), sources="none",
            opt_in: bool = False, enabled: bool = True, **manifest) -> BuddyOffer:
    made = BuddyManifest(id=buddy_id, name=buddy_id.title() + " Buddy", klass="A", summary=f"Helps with {buddy_id}.",
                         audiences=audiences, intents=(Intent("main", examples),), requires=requires,
                         system_prompt=f"You help with {buddy_id}.", on_failure=on_failure, memory_read=memory_read,
                         sources=sources, **manifest)
    return BuddyOffer(manifest=made, ceiling=ceiling, memory_opt_in=opt_in, enabled=enabled)


def service(buddy_id: str, examples: tuple[str, ...] = (), *, klass: str = "B", ceiling: int = D0,
            user_roles=("user",), context_policy: str = "full", enabled: bool = True) -> BuddyOffer:
    made = BuddyManifest(id=buddy_id, name=buddy_id.title(), klass=klass, summary=f"The {buddy_id} service.",
                         roles={"user": ("read",)}, intents=(Intent("main", examples),),
                         tools=(ToolSpec("chat"),), context_policy=context_policy)
    return BuddyOffer(manifest=made, ceiling=ceiling, user_roles=user_roles, enabled=enabled)


def ok(text: str, *, data_class: Optional[int] = D0, evidence=(), cards=(), proposals=(), usage=None) -> Envelope:
    return Envelope(status="ok", result={"text": text}, data_class=data_class, evidence=list(evidence),
                    cards=list(cards), action_proposals=list(proposals),
                    usage=usage if usage is not None else {"model_calls": 1, "input_tokens": 40, "output_tokens": 20})


class FakeBuddies:
    """The Registry and the Gateway. `tools[(buddy, tool)]` and `interfaces_answers[interface]` are an
    Envelope, an exception to raise, or a function of (payload, ctx)."""

    def __init__(self, offers=(), *, bindings=None, interfaces=None, tools=None, answers=None, delay=None) -> None:
        self.offer_list = list(offers)
        self.bindings = dict(bindings or {})
        self.interfaces = dict(interfaces or {})
        self.tools = dict(tools or {})
        self.answers = dict(answers or {})
        self.delay = dict(delay or {})          # buddy or interface id -> seconds
        self.calls: list[tuple[str, str, dict, Any]] = []
        self.routes: list[Any] = []
        self.offers_asked = 0
        self.fail_offers = False
        self.fail_record = False
        self.running = 0
        self.max_running = 0

    async def offers(self, session):
        self.offers_asked += 1
        if self.fail_offers:
            raise RuntimeError("registry down: secret-registry-detail")
        return list(self.offer_list)

    async def binding(self, interface, session):
        return self.bindings.get(interface)

    async def interface(self, interface_id):
        return self.interfaces.get(interface_id)

    async def _answer(self, key: str, script: Any, payload: dict, ctx: Any) -> Envelope:
        self.running += 1
        self.max_running = max(self.max_running, self.running)
        try:
            if self.delay.get(key):
                await asyncio.sleep(self.delay[key])
            if callable(script):
                script = script(payload, ctx)
            if isinstance(script, BaseException):
                raise script
            return script
        finally:
            self.running -= 1

    async def call_tool(self, buddy_id, tool, payload, ctx):
        self.calls.append((buddy_id, tool, payload, ctx))
        return await self._answer(buddy_id, self.tools.get((buddy_id, tool)), payload, ctx)

    async def call_interface(self, interface, tool, payload, ctx):
        self.calls.append((interface, tool, payload, ctx))
        return await self._answer(interface, self.answers.get(interface), payload, ctx)

    async def record_route(self, decision):
        if self.fail_record:
            raise RuntimeError("route log down")
        self.routes.append(decision)

    async def tool_calls(self, trace_id):
        return []


def answer_interface(interface_id: str, data_class: int = D0) -> InterfaceSpec:
    return InterfaceSpec(id=interface_id, data_class=data_class,
                         tools=(ToolSpec("get", kind="lookup"), ToolSpec("ask", kind="answer")))


class FakeRouter:
    """A scripted model. `script[role line]` is the answer text, a CallResult, an exception to raise,
    or a function of the messages. A role with no script answers "ok"."""

    def __init__(self, script=None, *, delay: float = 0.0) -> None:
        self.script = dict(script or {})
        self.delay = delay
        self.calls: list[dict] = []

    def of(self, role: str) -> list[dict]:
        return [c for c in self.calls if c["role"] == role]

    async def chat(self, messages, *, mode, task_type, difficulty, max_tokens, **extra) -> CallResult:
        role = messages[0]["content"].splitlines()[0]
        self.calls.append({"role": role, "messages": messages, "mode": mode, "max_tokens": max_tokens, **extra})
        if self.delay:
            await asyncio.sleep(self.delay)
        out = self.script.get(role, "ok")
        if callable(out):
            out = out(messages)
        if isinstance(out, BaseException):
            raise out
        if isinstance(out, str):
            return CallResult(text=out, model="fake/model", tokens_in=50, tokens_out=25, latency_ms=3,
                              finish_reason="stop")
        return out

    async def suggest(self, task_type, difficulty, mode):
        return None

    def prompt_text(self) -> str:
        """Everything any model was sent, as one string."""
        return "\n".join(m["content"] for c in self.calls for m in c["messages"])


class FakeEmbedder:
    """Hashes content words into a small vector: texts that share words are close."""

    def __init__(self, fail: bool = False, bad: Any = None) -> None:
        self.fail, self.bad, self.asked = fail, bad, 0

    async def embed(self, texts):
        self.asked += 1
        if self.fail:
            raise RuntimeError("embedding service down")
        if self.bad is not None:
            return self.bad
        return [self.vector(t) for t in texts]

    @staticmethod
    def vector(text: str) -> list[float]:
        out = [0.0] * DIMS
        for stem in set(content_stems(text, STOP)):
            out[int(hashlib.sha256(stem.encode()).hexdigest(), 16) % DIMS] += 1.0
        return out


class FakeMemory:
    def __init__(self, turns=(), files=()) -> None:
        self.turns, self.file_list = list(turns), list(files)
        self.turn_scopes: list[Any] = []
        self.file_scopes: list[Any] = []

    async def recent_turns(self, chat, scope, *, before_seq=None, limit=8):
        self.turn_scopes.append(scope)
        return sorted(self.turns, key=lambda t: t.seq, reverse=True)[:limit]

    async def files(self, chat, scope):
        self.file_scopes.append(scope)
        return list(self.file_list)


class FakeContext:
    """Stands in for build_context: records how it was asked and returns a fixed package."""

    def __init__(self, items=(), *, files=(), fail: bool = False) -> None:
        self.items, self.files, self.fail = list(items), list(files), fail
        self.asked: list[dict] = []

    async def __call__(self, question, scope, model, chat=None, ceiling_tokens=None, **kwargs):
        self.asked.append({"question": question, "scope": scope, "model": model, "chat": chat, **kwargs})
        if self.fail:
            raise RuntimeError("memory store down")
        return ContextPackage(items=list(self.items), files=list(self.files), disclosure_id="disc-1")


def item(item_id: str, text: str, data_class: int = D1, index: str = "knowledge") -> ContextItem:
    return ContextItem(index=index, id=item_id, version=1, text=text, score=0.9, data_class=data_class,
                       cite="handbook.md > Leave")


def turn(seq: int, text: str, *, data_class: Optional[int] = None, buddy: Optional[str] = None,
         role: str = "user") -> Turn:
    return Turn(id=f"m{seq}", seq=seq, role=role, text=text, data_class=data_class, buddy_id=buddy)


def file(file_id: str, data_class: int) -> FileRef:
    return FileRef(id=file_id, name=f"{file_id}.pdf", data_class=data_class)


def steps_json(*steps: tuple[str, str]) -> str:
    return json.dumps({"steps": [{"buddy": b, "ask": a} for b, a in steps]})


def all_text(value: Any) -> str:
    """Every string anywhere inside an event, a row or a log, for 'holds no text' checks."""
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        return " ".join(all_text(k) + " " + all_text(v) for k, v in value.items())
    if isinstance(value, (list, tuple, set)):
        return " ".join(all_text(v) for v in value)
    if hasattr(value, "__dict__"):
        return all_text(vars(value))
    return ""
