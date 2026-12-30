"""One request end to end, with small fakes: no store, no buddy, no model, no network."""
from __future__ import annotations

import asyncio
import json
from dataclasses import replace

import pytest

from floorch import prompts
from floorch.client import CallResult
from floorch.contracts import (
    ROLE_ANSWER, ROLE_BUDDY_A, ROLE_COMPOSE_ANSWER, ROLE_MEMORY_PLAN, ROLE_RERANK, ROLE_ROUTE_CONFIRM, BuddyManifest,
    BuddyOffer, ChatRef, Envelope, GatewayError, Hit, HopRecord, Intent, MemoryUnavailable, ModelInfo, SearchResult,
    Session, ToolSpec, Trail, Turn,
)
from floorch.pipeline import EMPTY_MESSAGE, NO_MODEL, TOO_LONG, TURNS_HELD_BACK, handle_request, render_turn
from floorch.settings import DEFAULTS
from floorch.textutil import stem, words

MODEL = ModelInfo("fake/path", 32000, max_data_class=2)
SECRET = "the vault opens at noon"


class Memory:
    """One list of rows. A row matches when it shares a word with the query."""

    def __init__(self, rows=(), turns=(), down=False):
        self.rows, self.turns, self.down, self.disclosed = list(rows), list(turns), down, []

    async def search(self, index, query, way, scope, *, spaces=None, chat=None, k=20):
        if self.down:
            raise MemoryUnavailable("down")
        want = {stem(w) for w in words(query)}
        hits = [replace(h, trail=[Trail(index, query, way, 1)]) for h in self.rows
                if h.index == index and want & {stem(w) for w in words(h.text)}]
        return SearchResult(hits[:k])

    async def recent_turns(self, chat, scope, *, before_seq=None, limit=8):
        rows = [t for t in self.turns if before_seq is None or t.seq < before_seq]
        return sorted(rows, key=lambda t: -t.seq)[:limit]

    async def files(self, chat, scope):
        return []

    async def summaries(self, chat, scope, *, before_seq):
        return []

    async def open_evidence(self, ref, scope):
        return None

    async def record_disclosure(self, scope, request_id, items):
        self.disclosed.append((scope.reader, scope.buddy_id, list(items)))
        return f"d{len(self.disclosed)}"


class Router:
    """Answers each job in the shape it asks for. `off` names jobs that fail."""

    def __init__(self, off=(), plan=None, confirm=None, say="Here is the answer [1]."):
        self.off, self.plan, self.confirm, self.say, self.calls = set(off), plan, confirm, say, []

    def job(self, system):
        first = system.split("\n", 1)[0]
        names = {ROLE_MEMORY_PLAN: "plan", ROLE_RERANK: "rerank", ROLE_ROUTE_CONFIRM: "confirm", ROLE_ANSWER: "answer",
                 ROLE_BUDDY_A: "buddy", ROLE_COMPOSE_ANSWER: "compose"}
        return names.get(first) or ("manager" if "manager of a small team" in system else "agent")

    async def chat(self, messages, *, mode, task_type, difficulty, max_tokens, private=False):
        job, user = self.job(messages[0]["content"]), messages[-1]["content"]
        self.calls.append({"job": job, "private": private, "shown": "\n".join(m["content"] for m in messages)})
        if job in self.off or "all" in self.off:
            return CallResult(text="", error="HTTP 503: down, prompt was: " + user)
        if job == "plan":
            body = json.loads(user)
            text = json.dumps({"indexes": list(body["allowed_indexes"]), "spaces": [], "queries": [], "needs_history": False})
        elif job == "rerank":
            text = json.dumps({"scores": [[p["n"], 0.9] for p in json.loads(user)["passages"]]})
        elif job == "confirm":
            text = json.dumps({"steps": self.confirm or []})
        elif job == "manager":
            text = json.dumps(self.plan)
        elif job == "compose":
            text = "Both parts in one answer."
        else:
            text = self.say
        return CallResult(text=text, model="fake/m", tokens_in=10, tokens_out=5, finish_reason="stop")

    async def suggest(self, task_type, difficulty, mode):
        return None

    def jobs(self):
        return [c["job"] for c in self.calls]


class Buddies:
    def __init__(self, offers, answers=None, broken_log=False):
        self.list, self.answers, self.broken_log = offers, answers or {}, broken_log
        self.asked, self.routes, self.rows = [], [], []

    async def offers(self, session):
        return self.list

    async def binding(self, interface, session):
        return None

    async def interface(self, interface_id):
        return None

    async def call_tool(self, buddy_id, tool, payload, ctx):
        self.asked.append((buddy_id, payload["message"]))
        answer = self.answers.get(buddy_id, Envelope(result={"text": f"{buddy_id} says 42."}, data_class=0))
        self.rows.append(HopRecord(ctx.request_id, ctx.trace_id, buddy_id, tool, ctx.parent_request_id))
        if isinstance(answer, Exception):
            raise answer
        return replace(answer, request_id=ctx.request_id)

    async def call_interface(self, interface, tool, payload, ctx):
        raise GatewayError("NOT_CONFIGURED")

    async def record_route(self, decision):
        if self.broken_log:
            raise RuntimeError("log down")
        self.routes.append(decision)

    async def tool_calls(self, trace_id):
        if self.broken_log:
            raise RuntimeError("log down")
        return [r for r in self.rows if r.trace_id == trace_id]


class Embedder:
    async def embed(self, texts):
        vocabulary = sorted({stem(w) for t in texts for w in words(t)})
        return [[float(v in {stem(w) for w in words(t)}) for v in vocabulary] for t in texts]


def service(id_, example, ceiling=0, klass="B"):
    manifest = BuddyManifest(id_, f"{id_.title()} Buddy", klass=klass, summary="A test buddy.", audiences=("member",),
                             roles={"user": ()}, tools=(ToolSpec("chat"),), intents=(Intent("main", (example,)),),
                             system_prompt="Help.")
    return BuddyOffer(manifest, ceiling=ceiling, user_roles=("user",))


ENGINE = service("engine", "check engine temperature")
TYRES = service("tyres", "measure tyre pressure")


def row(id_, text, index="memories", data_class=1, **meta):
    return Hit(index, id_, text, 0.9, data_class=data_class, meta=meta)


def ask(message, *, memory=None, router=None, buddies=None, session=None, **kw):
    return asyncio.run(handle_request(
        message, session or Session(1, model=MODEL), router=router if router is not None else Router(),
        memory=memory or Memory(), buddies=buddies, embedder=Embedder(), **kw))


# --- general chat -------------------------------------------------------------------------------------

def test_general_chat_answers_from_memory_and_shows_its_sources():
    memory, router = Memory([row("m1", "The garage meeting is on Tuesday")]), Router()
    r = ask("When is the garage meeting planned?", memory=memory, router=router)
    assert r.path == "general" and r.answer == "Here is the answer [1]." and r.data_class == 1
    assert [(s["n"], s["id"]) for s in r.sources] == [(1, "m1")] and "Tuesday" in router.calls[-1]["shown"]
    assert memory.disclosed == [("main_chat", None, [("memories", "m1")])]
    assert "[1] memory" in render_turn(r)


def test_nothing_stored_means_no_sources_and_no_class():
    r = ask("When is the garage meeting planned?")
    assert r.sources == [] and r.data_class is None and r.answer


def test_a_stale_page_is_named_in_the_notes():
    page = row("k1", "Garage rules for visitors", "knowledge", file_path="ops/garage.md", heading_path="Visitors", stale=True)
    r = ask("What are the garage rules for visitors?", memory=Memory([page]))
    assert any("ops/garage.md" in n and prompts.STALE_NOTE in n for n in r.notes)


@pytest.mark.parametrize("message, answer", [("   ", EMPTY_MESSAGE), ("word " * 40000, TOO_LONG)])
def test_a_message_that_cannot_be_taken_calls_no_model(message, answer):
    router = Router()
    assert ask(message, router=router).answer == answer and router.calls == []


@pytest.mark.parametrize("router", [Router(off=["all"]), None])
def test_without_a_model_it_says_so_and_hands_over_what_it_found(router):
    memory = Memory([row("m1", "The garage meeting is on Tuesday")])
    r = asyncio.run(handle_request("When is the garage meeting planned?", Session(1, model=MODEL), router=router, memory=memory))
    assert r.answer.startswith(NO_MODEL) and "Tuesday" in r.answer and "prompt was" not in render_turn(r) + str(r.to_dict())


def test_on_a_local_path_every_call_is_marked_private():
    local, outside = Router(), Router()
    memory = Memory([row("m1", "garage meeting diagnosis", data_class=3)])
    ask("When is the garage meeting planned?", memory=memory, router=local,
        session=Session(1, model=ModelInfo("local", 32000, external=False, max_data_class=3)))
    ask("When is the garage meeting planned?", memory=memory, router=outside)
    assert local.calls and all(c["private"] for c in local.calls) and not any(c["private"] for c in outside.calls)
    assert not any("diagnosis" in c["shown"] for c in outside.calls)


def test_the_class_of_earlier_answers_is_carried_on():
    turns = [Turn("t1", 1, "user", "garage?"), Turn("t2", 2, "assistant", "It cost 900.", data_class=2)]
    session = Session(1, model=MODEL, chat=ChatRef("brain", "c1", 2))
    assert ask("And when is the garage meeting planned?", memory=Memory(turns=turns), session=session).data_class == 2


# --- one buddy --------------------------------------------------------------------------------------------

def test_a_buddy_picked_from_the_message():
    env = Envelope(result={"text": "90 degrees."}, cards=[{"type": "metric"}], evidence=[{"ref": "e1", "label": "sensor"}],
                   action_proposals=[{"action": "tasks__create", "summary": "Book a check"}], data_class=0)
    buddies = Buddies([ENGINE, TYRES], {"engine": env})
    r = ask("check the engine temperature", buddies=buddies)
    assert r.path == "buddy" and r.answer == "90 degrees." and r.cards and r.proposals and r.sources[0]["id"] == "e1"
    assert r.route.method == "intent" and buddies.routes[0].chosen == "engine" and [h.buddy for h in r.hops] == ["engine"]
    assert any("You can choose another" in n for n in r.notes) and "Proposed, not done\n- Book a check" in render_turn(r)


@pytest.mark.parametrize("code, general", [("TIMEOUT", True), ("UNAVAILABLE", True), ("CONSENT_REQUIRED", False),
                                           ("QUOTA_EXCEEDED", False), ("ACCESS_DENIED", False)])
def test_when_a_routed_buddy_fails(code, general):
    buddies = Buddies([ENGINE], {"engine": GatewayError(code, "stack trace at 10.0.0.1")})
    r = ask("check the engine temperature", buddies=buddies)
    assert (r.path == "general") is general and "10.0.0.1" not in render_turn(r)
    assert ("General chat answers instead" in r.answer) is general and r.answer


def test_a_pinned_buddy_that_fails_says_why_and_nothing_else_answers():
    router = Router()
    r = ask("check the engine temperature", buddies=Buddies([ENGINE], {"engine": GatewayError("TIMEOUT")}), router=router,
            session=Session(1, model=MODEL, pinned_buddy="engine"))
    assert r.path == "buddy" and "took too long" in r.answer and "answer" not in router.jobs()


def test_a_pinned_buddy_nobody_offers():
    r = ask("hello there friend", buddies=Buddies([]), session=Session(1, model=MODEL, pinned_buddy="ghost"))
    assert r.path == "buddy" and r.buddy_results[0].error_code == "NOT_FOUND" and r.answer


def test_a_class_a_buddy_without_sources_says_so():
    r = ask("tidy up my notes please", buddies=Buddies([service("tidy", "tidy up my notes", klass="A")]))
    assert r.route.chosen == "tidy" and prompts.SOURCES_USED_NONE in r.answer


def test_a_reason_from_a_regulated_buddy_keeps_its_label():
    health = service("engine", "check engine temperature", ceiling=3, klass="C")
    env = Envelope(status="abstained", abstain_reason="Your test is still at the lab.", data_class=3)
    r = ask("check the engine temperature", buddies=Buddies([health], {"engine": env}))
    assert r.answer == "Your test is still at the lab." and r.data_class == 3


def test_only_the_sources_an_answer_cites_are_shown():
    memory = Memory([row("m1", "The garage meeting is on Tuesday"), row("m2", "The garage meeting room is cold")])
    message = "When is the garage meeting planned?"
    assert [x["id"] for x in ask(message, memory=memory, router=Router(say="On Tuesday [1].")).sources] == ["m1"]
    assert len(ask(message, memory=memory, router=Router(say="On Tuesday.")).sources) == 2, "nothing cited: any may be used"


def test_the_user_can_correct_the_choice():
    buddies = Buddies([ENGINE, TYRES])
    assert ask("check the engine temperature", buddies=buddies, correction="tyres").buddy_results[0].buddy == "tyres"
    r = ask("check the engine temperature", buddies=buddies, correction="general")
    assert r.path == "general" and buddies.routes[-1].corrected


# --- several buddies, and general chat beside them -----------------------------------------------------------

BOTH = [{"buddy": "engine", "ask": "check the engine temperature"}, {"buddy": "tyres", "ask": "measure the tyre pressure"}]


def test_two_buddies_one_answer():
    buddies = Buddies([ENGINE, TYRES])
    r = ask("check the engine temperature and measure the tyre pressure", buddies=buddies, router=Router(confirm=BOTH))
    assert r.path == "composed" and r.answer.startswith("Both parts") and sorted(b for b, _ in buddies.asked) == ["engine", "tyres"]
    assert len({h.request_id for h in r.hops}) == 2 and {h.parent_request_id for h in r.hops} == {r.request_id}


def test_the_part_no_buddy_takes_is_answered_by_general_chat():
    buddies, memory = Buddies([ENGINE, TYRES]), Memory([row("m1", "The garage meeting is on Tuesday")])
    router = Router(confirm=BOTH[:1])
    r = ask("check the engine temperature and tell me the garage meeting day", buddies=buddies, memory=memory, router=router)
    assert r.path == "composed" and [b for b, _ in buddies.asked] == ["engine"] and "garage" not in buddies.asked[0][1]
    assert r.route.rest and {"m1"} <= {s["id"] for s in r.sources} and "n" not in r.sources[0]


def test_one_failing_part_is_named_and_the_other_still_answers():
    buddies = Buddies([ENGINE, TYRES], {"tyres": GatewayError("UNAVAILABLE", "secret host")})
    r = ask("check the engine temperature and measure the tyre pressure", buddies=buddies, router=Router(confirm=BOTH))
    assert "engine says 42" in r.answer and any("Tyres Buddy" in m for m in r.missing) and "secret" not in render_turn(r)


# --- a big task -------------------------------------------------------------------------------------------------

TASK = "Check the car before the long trip to the coast and then write a short report about it for the whole family."
PLAN = {"facts": [], "subtasks": [
    {"id": "a", "title": "Engine", "instruction": "check the engine temperature", "task_type": "qa", "difficulty": "easy",
     "agent": "buddy:engine", "depends_on": []},
    {"id": "b", "title": "Report", "instruction": "write the trip report", "task_type": "writing", "difficulty": "easy",
     "depends_on": ["a"]}]}


def test_a_split_task_gives_one_part_to_a_buddy_and_memory_to_the_others():
    buddies, router = Buddies([ENGINE]), Router(plan=PLAN)
    r = ask(TASK, buddies=buddies, router=router, split=True, memory=Memory([row("m1", "The trip starts on Friday")]))
    assert r.path == "split" and buddies.asked == [("engine", "check the engine temperature")]
    agent = next(c["shown"] for c in router.calls if c["job"] == "agent")
    assert "engine says 42" in agent and "The trip starts on Friday" in agent and r.run.run_dir is None
    assert buddies.routes[-1].steps[0].buddy == "engine" and r.missing == []
    assert "Friday" not in next(c["shown"] for c in router.calls if c["job"] == "manager"), "the manager writes the buddies' asks"


def test_a_result_above_the_model_path_is_shown_to_the_user_but_to_no_model():
    health = service("engine", "check engine temperature", ceiling=3, klass="C")
    buddies, router = Buddies([health], {"engine": Envelope(result={"text": SECRET}, data_class=3)}), Router(plan=PLAN)
    r = ask(TASK, buddies=buddies, router=router, split=True)
    assert SECRET in r.answer and r.data_class == 3 and not any(SECRET in c["shown"] for c in router.calls)


def test_a_task_the_manager_keeps_whole_is_answered_as_one():
    plan = {"facts": [], "subtasks": [PLAN["subtasks"][1] | {"depends_on": []}]}
    router = Router(plan=plan)
    r = ask(TASK, router=router, split=True)
    assert r.path == "general" and "agent" not in router.jobs() and r.calls[0][0] == "manager"


@pytest.mark.parametrize("session, kw", [
    (Session(None, reader="website", model=MODEL), {"split": True}), (Session(1, model=MODEL, pinned_buddy="engine"), {"split": True}),
    (Session(1, model=MODEL), {"split": False}), (Session(1, model=MODEL), {})])
def test_when_a_message_is_not_split(session, kw):
    router = Router(plan=PLAN)
    ask(TASK, router=router, buddies=Buddies([ENGINE]), session=session, **kw)
    assert "manager" not in router.jobs()


# --- nothing breaks the request, nothing leaks --------------------------------------------------------------------

def test_logs_and_events_hold_no_text():
    events, memory = [], Memory([row("m1", SECRET + " in the garage meeting")])
    buddies = Buddies([ENGINE, TYRES])
    r = ask("check the engine temperature and tell me the garage meeting day", buddies=buddies, memory=memory,
            router=Router(confirm=BOTH[:1]), on_event=lambda kind, what: events.append((kind, what)))
    logged = json.dumps([r.to_dict(), events], default=str)
    assert not any(t in logged for t in (SECRET, "garage", "says 42", "temperature")) and {"request.start", "request.end"} <= {k for k, _ in events}


def test_broken_listeners_logs_and_stores_never_break_the_answer():
    def bad(kind, what):
        raise RuntimeError("listener")
    r = ask("check the engine temperature", buddies=Buddies([ENGINE], broken_log=True), memory=Memory(down=True), on_event=bad)
    assert r.answer == "engine says 42." and [h.buddy for h in r.hops] == ["engine"]
    assert ask("When is the garage meeting planned?", memory=Memory(down=True), on_event=bad).answer


def test_the_user_is_told_when_earlier_turns_were_held_back():
    training = ModelInfo("may/train", 32000, max_data_class=1)
    session = Session(1, model=training, chat=ChatRef("brain", "c1", 2))
    router = Router()
    memory = Memory(turns=[Turn("t1", 1, "user", "my salary is 900"), Turn("t2", 2, "assistant", "noted")])
    r = ask("What did I say earlier about that?", session=session, router=router, memory=memory)
    assert TURNS_HELD_BACK in r.notes and not any("salary" in c["shown"] for c in router.calls)
    r = ask("When is the garage meeting planned?", session=session, router=router, memory=memory)
    assert TURNS_HELD_BACK not in r.notes, "not said when the message does not need them"


@pytest.mark.parametrize("broken", ["hangs", "raises", "answers junk"])
def test_a_manager_that_breaks_does_not_stop_the_answer(broken):
    class Manager(Router):
        async def chat(self, messages, **kw):
            if self.job(messages[0]["content"]) != "manager":
                return await super().chat(messages, **kw)
            if broken == "hangs":
                await asyncio.sleep(30)
            if broken == "raises":
                raise RuntimeError("secret host")
            return "not a call result"
    quick = replace(DEFAULTS, superagent=replace(DEFAULTS.superagent, model_call_timeout_s=0.3))
    r = ask(TASK, router=Manager(), split=True, settings=quick)
    assert r.path == "general" and r.answer.startswith("Here is the answer") and r.seconds < 3


def test_a_failing_agent_shows_a_plain_reason_in_the_split_answer():
    router = Router(off=["agent"], plan=PLAN)
    r = ask(TASK, buddies=Buddies([ENGINE]), router=router, split=True)
    assert "the model service gave no answer" in " ".join(r.missing) and "HTTP" not in render_turn(r) and "prompt was" not in render_turn(r)


def test_the_scope_names_the_organisation_and_the_website_channel():
    seen = []

    class Watching(Memory):
        async def search(self, index, query, way, scope, **kw):
            seen.append((scope.reader, scope.org, scope.channel))
            return SearchResult([])
    ask("When is the garage meeting planned?", memory=Watching(), session=Session(1, org="acme", model=MODEL))
    ask("What does it cost per month here?", memory=Watching(), session=Session(None, org="acme", reader="website", channel="shop", model=MODEL))
    assert set(seen) == {("main_chat", "acme", None), ("website", "acme", "shop")}


def test_the_whole_request_has_one_time_limit():
    class Stuck(Buddies):
        async def call_tool(self, *a):
            await asyncio.sleep(30)
    quick = replace(DEFAULTS, superagent=replace(DEFAULTS.superagent, request_budget_s=0.4))
    r = ask("check the engine temperature", buddies=Stuck([ENGINE]), settings=quick)
    assert r.seconds < 3 and "took too long" in r.answer
