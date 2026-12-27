"""What a server gets back from a request, on every path: whether there is an answer and why not, ids, counts, cards and
jobs. And what the user reads when something was too big, too slow or stopped."""
from __future__ import annotations

import asyncio
import json
import random
import selectors
import uuid
from dataclasses import replace

import pytest

from floorch import pipeline
from floorch.client import CallResult
from floorch.contracts import (
    ERROR_CODES, GENERAL, ChatRef, ComposeStep, Envelope, GatewayError, ModelInfo, RequestState, RouteDecision, Session, Turn, log_id,
)
from floorch.pipeline import NO_MODEL, NO_TIME, SLOW_MODEL, TASK_FAILED, TASK_TOO_LONG, TOO_LONG, handle_request, render_turn
from floorch.pool import estimate_tokens

from .test_pipeline import BOTH, ENGINE, MODEL, PLAN, TASK, TYRES, Buddies, Embedder, Memory, Router, ask, row, service
from .test_pipeline_guarantees import MEETING, quick

CHECK, TWO = "check the engine temperature", "check the engine temperature and measure the tyre pressure"
MIXED = "check the engine temperature and tell me the garage meeting day"
PINNED = Session(1, model=MODEL, pinned_buddy="engine")
ABSTAINS = Envelope(status="abstained", abstain_reason="No report for this car.", data_class=0)
ASKS = Envelope(status="needs_input", result={"text": "Which car?"}, cards=[{"type": "form"}], data_class=0)
JOB = Envelope(status="job", job={"id": "j-1", "state": "queued", "poll_after_s": 5, "log": {"text": "secret"}}, data_class=0)
AGENTS = {"facts": [], "subtasks": [PLAN["subtasks"][1] | {"id": i, "title": f"Part {i}", "depends_on": []} for i in "ab"]}


def engine(answer=None, **kw):
    """What a request needs so that the engine buddy gives this answer."""
    return {"buddies": Buddies([ENGINE], {"engine": answer} if answer else {}), **kw}


def helper(id_, example, **offer):
    """A Class A buddy that may read memory."""
    made = service(id_, example, klass="A", ceiling=1)
    return replace(made, memory_opt_in=True, manifest=replace(made.manifest, memory_read=("personal",)), **offer)


class Only(Router):
    """A router that does something of its own for some jobs."""

    def __init__(self, jobs, act, **kw):
        super().__init__(**kw)
        self.jobs_, self.act = jobs, act

    async def chat(self, messages, **kw):
        if self.job(messages[0]["content"]) in self.jobs_:
            made = await self.act()
            if made is not None:
                return made
        return await super().chat(messages, **kw)


async def hang():
    await asyncio.sleep(3600)


async def cancel():
    raise asyncio.CancelledError


# --- is there an answer, and why not --------------------------------------------------------------------------

@pytest.mark.parametrize("message, kw, path, status, code", [
    ("   ", {}, "general", "failed", "INVALID_INPUT"),
    ("word " * 40000, {}, "general", "failed", "INVALID_INPUT"),
    (MEETING, {}, "general", "ok", None),
    (MEETING, {"router": Router(off=["all"])}, "general", "failed", "UNAVAILABLE"),
    (MEETING, {"router": Router(say="")}, "general", "failed", "UNAVAILABLE"),
    (MEETING, {"session": Session(1, model=MODEL, reader="nobody")}, "general", "failed", "INTERNAL_ERROR"),
    (CHECK, engine(), "buddy", "ok", None),
    (CHECK, engine(ABSTAINS), "buddy", "ok", None),
    (CHECK, engine(ASKS), "buddy", "ok", None),
    (CHECK, engine(JOB), "buddy", "ok", None),
    (CHECK, engine(GatewayError("TIMEOUT")), "general", "ok", None),                       # general chat stands in
    (CHECK, engine(GatewayError("TIMEOUT"), router=Router(off=["all"])), "general", "failed", "UNAVAILABLE"),
    (CHECK, engine(GatewayError("CONSENT_REQUIRED")), "buddy", "failed", "CONSENT_REQUIRED"),
    (CHECK, engine(GatewayError("TIMEOUT"), session=PINNED), "buddy", "failed", "TIMEOUT"),
    (CHECK, {"buddies": Buddies([]), "session": PINNED}, "buddy", "failed", "NOT_FOUND"),
    ("tidy up my notes", {"buddies": Buddies([helper("tidy", "tidy up my notes")]), "router": Router(off=["buddy"])}, "buddy",
     "failed", "UNAVAILABLE"),                                                             # it abstains, but its model was down
    (TWO, {"buddies": Buddies([ENGINE, TYRES], {"tyres": GatewayError("UNAVAILABLE")}), "router": Router(confirm=BOTH)}, "composed",
     "ok", None),
    (TWO, {"buddies": Buddies([ENGINE, TYRES], {"engine": GatewayError("TIMEOUT"), "tyres": GatewayError("UNAVAILABLE")}),
           "router": Router(confirm=BOTH)}, "composed", "failed", "TIMEOUT"),
    (MIXED, engine(GatewayError("TIMEOUT"), router=Router(off=["answer"], confirm=BOTH[:1])), "composed", "failed", "TIMEOUT"),
    (TASK, engine(router=Router(plan=PLAN), split=True), "split", "ok", None),
    (TASK, engine(ASKS, router=Router(plan=PLAN), split=True), "split", "ok", None),        # the question is a response
    (TASK, engine(router=Router(plan=PLAN, off=["agent"]), split=True), "split", "ok", None),
    (TASK, engine(GatewayError("RATE_LIMITED"), router=Router(plan=PLAN), split=True), "split", "failed", "RATE_LIMITED"),
    (TASK, {"router": Router(plan=AGENTS, off=["agent"]), "split": True}, "split", "failed", "UNAVAILABLE"),
    (TASK, {"router": Only(["agent"], hang, plan=AGENTS), "split": True, "settings": quick(pipeline={"split_budget_s": 0.5})},
     "split", "failed", "TIMEOUT")])
def test_the_server_is_told_whether_there_is_an_answer_and_why_not(message, kw, path, status, code):
    ends = []
    r = ask(message, on_event=lambda kind, what: ends.append(what) if kind == "request.end" else None, **kw)
    assert (r.path, r.status, r.error_code) == (path, status, code) and r.answer and code in (None, *ERROR_CODES)
    for told in (r.to_dict(), *ends):
        assert (told["status"], told["error_code"]) == (status, code)
    assert len(ends) == 1


def test_a_broken_ending_does_not_take_an_answer_away(monkeypatch):
    async def broken(*args):
        raise RuntimeError("secret")
    monkeypatch.setattr(pipeline, "_finish", broken)
    assert (ask(MEETING).status, ask(MEETING).answer) == ("ok", "Here is the answer [1].")


@pytest.mark.parametrize("case, says, code", [("down", NO_MODEL, "UNAVAILABLE"), ("slow", SLOW_MODEL, "TIMEOUT"),
                                              ("no time left", NO_TIME, "TIMEOUT")])
def test_the_sentence_names_the_real_reason_and_hands_over_what_was_found(case, says, code):
    now = [0.0]

    class Late(Memory):
        async def record_disclosure(self, scope, request_id, items):
            now[0] += 3600 if case == "no time left" else 0
            return await super().record_disclosure(scope, request_id, items)
    router = {"down": Router(off=["answer"]), "slow": Only(["answer"], hang), "no time left": Router()}[case]
    r = ask(MEETING, router=router, memory=Late([row("m1", "The garage meeting is on Tuesday")]), clock=lambda: now[0],
            settings=quick(model_call_timeout_s=0.1))
    assert r.answer.startswith(says) and "Tuesday" in r.answer and r.error_code == code
    assert "answer" not in router.jobs() or case != "no time left"


@pytest.mark.parametrize("act, why", [(hang, "the model service took too long"), (cancel, "the model service gave no answer")])
def test_a_part_of_a_split_task_names_the_real_reason_too(act, why):
    r = ask(TASK, router=Only(["agent"], act, plan=AGENTS), split=True, settings=quick(pipeline={"split_call_timeout_s": 0.03}))
    assert len(r.missing) == 2 and all(line.endswith(f"failed after 3 tries: {why}") for line in r.missing)


def test_when_general_chat_fails_as_well_it_is_not_announced():
    r = ask(CHECK, **engine(GatewayError("TIMEOUT"), router=Router(off=["all"])))
    assert "General chat answers instead" not in r.answer and "took too long" in r.answer and NO_MODEL in r.answer


@pytest.mark.parametrize("reader, words_, taken", [("website", 1100, False), ("website", 900, True), ("main_chat", 1100, True)])
def test_a_visitor_of_the_website_cannot_send_any_amount_of_text(reader, words_, taken):
    router = Router()
    session = Session(None if reader == "website" else 1, reader=reader, model=ModelInfo("big/path", 200000, max_data_class=2))
    r = ask("word " * words_, session=session, router=router, split=False)
    assert (r.answer != TOO_LONG, bool(router.calls), r.status == "ok") == (taken,) * 3
    assert ask("word " * words_, session=session, settings=quick(pipeline={"website_message_tokens": 2000})).status == "ok"


# --- the finished prompt fits the window ------------------------------------------------------------------------

class Measured(Router):
    """Ranks a row by the number in it, the lowest first, and keeps the size of every call."""

    def __init__(self, **kw):
        super().__init__(**kw)
        self.sizes = []

    async def chat(self, messages, *, max_tokens, **kw):
        self.sizes.append(sum(estimate_tokens(m["content"]) for m in messages) + max_tokens)
        call = await super().chat(messages, max_tokens=max_tokens, **kw)
        if self.job(messages[0]["content"]) == "rerank":
            passages = json.loads(messages[-1]["content"])["passages"]
            call.text = json.dumps({"scores": [[p["n"], 0.95 - int(p["text"].split("part ")[1][:2]) / 100] for p in passages]})
        return call


def stub_route(monkeypatch, **decision):
    """The pipeline, with the routing decision given."""
    async def route(message, session, state, *, buddies, **kw):
        return RouteDecision(state.request_id, **decision), {o.manifest.id: o for o in buddies.list}, []
    monkeypatch.setattr(pipeline, "route", route)


PLANS = "What is the garage plan for the next weeks?"


@pytest.mark.parametrize("window, pairs, rows, more, gone", [
    (8000, 40, 20, 0, "items"), (8000, 2, 20, 3500, "items"), (6000, 30, 20, 1200, "items"), (4000, 30, 3, 1800, "turns"),
    (4000, 0, 20, 0, ""), (32000, 40, 20, 0, "")])
def test_the_finished_prompt_fits_and_the_result_names_what_stands_in_it(monkeypatch, window, pairs, rows, more, gone):
    """`more`: the words of the message beside the part that general chat answers. `gone`: up to where rows had to go."""
    full, fitted = [], pipeline._fitted
    monkeypatch.setattr(pipeline, "_fitted", lambda req, ask, package: full.append(package) or fitted(req, ask, package))
    if more:
        stub_route(monkeypatch, chosen="engine", method="composed", steps=[ComposeStep("s1", "engine", CHECK)], rest=PLANS)
    turns = [Turn(f"t{n}", n, "user" if n % 2 else "assistant", f"turn {n:03} score", 0, "engine", () if n % 2 else ("engine",),
                  memory_spaces=()) for n in range(1, 2 * pairs + 1)]
    long = "check the engine and all the tyres, " * 25
    memory = Memory([row(f"m{n:02}", f"The garage plan part {n:02}: {long}") for n in range(rows)], turns)
    router = Measured(say="It is on the wall.")
    session = Session(1, model=ModelInfo("m", window, max_data_class=2), chat=ChatRef("brain", "c1", len(turns)))
    r = ask(PLANS + " well" * more, router=router, memory=memory, session=session, split=False, buddies=Buddies([ENGINE]))
    prompt = next(c["shown"] for c in router.calls if c["job"] == "answer")
    assert max(router.sizes) <= window and PLANS in prompt and r.status == "ok" and NO_MODEL not in render_turn(r)

    before, after = full[0], r.package
    cut_items, cut_turns = (len(rows_) - len(kept) for rows_, kept in (
        (before.items, after.items), (before.history.recent, after.history.recent)))
    assert after.items == before.items[:len(after.items)] and after.history.recent == before.history.recent[cut_turns:]
    assert (bool(cut_items), bool(cut_turns)) == (gone != "", gone == "turns") and not (cut_turns and after.items), "items go first"
    assert [n for n in range(rows) if f"part {n:02}" in prompt] == [int(i.id[1:]) for i in after.items]
    assert [t.text for t in turns if t.text in prompt] == [t.text for t in after.history.recent]
    assert {s["id"] for s in r.sources if s.get("index")} == {i.id for i in after.items}
    assert after.omitted.count - before.omitted.count == after.omitted.reasons.get("budget", 0) - before.omitted.reasons.get(
        "budget", 0) == cut_items
    no_room = "there was no room left for"
    assert not cut_items or no_room in " ".join(r.missing) and no_room in prompt, "the user and the model are both told"


def test_what_cannot_fit_is_called_too_long_and_nothing_else_is_blamed(monkeypatch):
    long = PLANS + " well" * 1800
    stub_route(monkeypatch, chosen="engine", method="composed", steps=[ComposeStep("s1", "engine", CHECK)], rest=long)
    r = ask(f"{CHECK}. {long}", session=Session(1, model=ModelInfo("m", 4000, max_data_class=2)), split=False,
            buddies=Buddies([ENGINE]), memory=Memory([row("m1", "The garage plan is on the wall")]))
    assert f"FloBrain: {TOO_LONG}" in r.missing and "did not respond" not in render_turn(r)
    assert r.status == "ok" and "engine says 42" in r.answer, "the buddy's part stands"


@pytest.mark.parametrize("budget_s, act, code, says", [
    (0.2, hang, "TIMEOUT", TASK_TOO_LONG), (600, cancel, "INTERNAL_ERROR", TASK_FAILED)])
def test_a_task_that_was_stopped_says_so(monkeypatch, budget_s, act, code, says):
    monkeypatch.setattr(pipeline, "orchestrate", lambda *args, **kw: act())
    r = ask(TASK, router=Router(plan=AGENTS), split=True, settings=quick(pipeline={"split_budget_s": budget_s}))
    assert (r.path, r.status, r.error_code, r.answer) == ("split", "failed", code, says)


# --- ids ------------------------------------------------------------------------------------------------------------

def test_ids_are_uuids_and_a_repeated_step_keeps_its_id():
    r = ask(TWO, buddies=Buddies([ENGINE, TYRES]), router=Router(confirm=BOTH))
    hops = [h.request_id for h in r.hops]
    assert all(str(uuid.UUID(i)) == i for i in (r.request_id, *hops)) and uuid.UUID(hex=r.trace_id).hex == r.trace_id
    assert len({r.request_id, *hops}) == 3 and hops == [RequestState(r.request_id, "").hop_request_id(n) for n in (1, 2)]
    for same in (r.request_id, uuid.UUID(r.request_id)):
        again = ask(TWO, buddies=Buddies([ENGINE, TYRES]), router=Router(confirm=BOTH), request_id=same)
        assert again.request_id == r.request_id and [h.request_id for h in again.hops] == hops and again.trace_id != r.trace_id


@pytest.mark.parametrize("message, kw", [(MEETING, {}), (MIXED, engine(router=Router(confirm=BOTH[:1]))),
                                         (TASK, engine(router=Router(plan=PLAN), split=True))])
def test_the_servers_own_ids_are_used_everywhere(message, kw):
    events = []
    r = ask(message, request_id="req-7", trace_id="trace-7", on_event=lambda kind, what: events.append(what), **kw)
    assert (r.request_id, r.trace_id) == ("req-7", "trace-7") and all(what["trace_id"] == "trace-7" for what in events)
    assert all((h.trace_id, h.parent_request_id, h.request_id[:6]) == ("trace-7", "req-7", "req-7.") for h in r.hops)


def test_a_uuid_is_never_taken_for_text():
    rnd = random.Random(3)
    for _ in range(500):
        made = uuid.UUID(int=rnd.getrandbits(128))
        assert all(log_id(i) == i for i in (str(made), made.hex, f"team:room:chat:message:{made}", f"{made}.h1"))


def test_calls_that_a_buddy_made_itself_stand_right_behind_it():
    class Nested(Buddies):
        async def tool_calls(self, trace_id):
            rows = await super().tool_calls(trace_id)
            return [replace(rows[1], request_id="0-nested", parent_request_id=rows[1].request_id, buddy="inner"), *reversed(rows)]
    r = ask(TWO, buddies=Nested([ENGINE, TYRES]), router=Router(confirm=BOTH))
    assert [h.buddy for h in r.hops] == ["engine", "tyres", "inner"]


# --- cards, jobs, counts ---------------------------------------------------------------------------------------------

def test_a_question_brings_its_form_and_a_started_job_can_be_followed():
    assert ask(CHECK, **engine(ASKS)).cards == [{"type": "form"}]
    assert ask(CHECK, **engine(replace(ABSTAINS, cards=[{"type": "metric"}]))).cards == []
    r = ask(CHECK, **engine(JOB))
    assert r.jobs == [{"buddy": "engine", "id": "j-1", "state": "queued", "poll_after_s": 5}], "plain values only"
    assert r.to_dict()["jobs"] == [{"buddy": "engine", "id": "j-1", "state": "queued"}] and ask(CHECK, **engine()).jobs == []


HOST_ASK, GUIDE_ASK = "please plan the garage meeting for us", "please prepare the trip to the coast"
HOST, GUIDE = helper("host", HOST_ASK), helper("guide", GUIDE_ASK)
GARAGE = [row("m1", "The garage meeting is on Tuesday", category="work"), row("m2", "The trip starts on Friday", category="work")]
CUT_OFF = {"text": "half", "finish_reason": "length"}


@pytest.mark.parametrize("message, kw", [
    (MEETING, {}), (HOST_ASK, {"buddies": Buddies([HOST])}), (HOST_ASK, {"buddies": Buddies([HOST]), "off": ["buddy"]}),
    (f"{HOST_ASK}, {GUIDE_ASK}, and when is the summer party?", {"buddies": Buddies([HOST, GUIDE]), "confirm": [
        {"buddy": "host", "ask": HOST_ASK}, {"buddy": "guide", "ask": GUIDE_ASK}]}),
    (TASK, {"buddies": Buddies([ENGINE]), "split": True, "plan": PLAN, "retry": True})])
def test_every_model_call_counts_once(message, kw):
    class Billed(Router):
        async def chat(self, messages, **more):
            call = replace(await super().chat(messages, **more), tokens_in=10, tokens_out=5, cost_usd=0.001, latency_ms=7)
            first_try = kw.get("retry") and self.job(messages[0]["content"]) == "agent" and self.jobs().count("agent") == 1
            return replace(call, **CUT_OFF) if first_try else call
    router = Billed(**{name: kw[name] for name in ("off", "confirm", "plan") if name in kw})
    r = ask(message, router=router, memory=Memory(GARAGE), **{k: v for k, v in kw.items() if k in ("buddies", "split")})
    calls, jobs = r.to_dict()["calls"], router.jobs()
    assert len(calls) == len(jobs) >= 3 and {"plan", "rerank"} <= set(jobs)
    assert (r.total_tokens, round(r.total_cost_usd, 6)) == (15 * len(calls), round(0.001 * len(calls), 6))
    roles = [c["role"] for c in calls]
    assert [roles.count(role) for role in ("memory plan", "memory rerank")] == [jobs.count(job) for job in ("plan", "rerank")]
    assert all(set(c) == {"role", "model", "tokens_in", "tokens_out", "cost_usd", "latency_ms", "error"} for c in calls)


# --- more buddies than one request may use ---------------------------------------------------------------------------

@pytest.mark.parametrize("more", [{}, {"steps": [ComposeStep("s1", "engine", CHECK)], "rest": MEETING}, {"chosen": "engine"}])
def test_a_buddy_that_was_left_out_is_named(monkeypatch, more):
    stub_route(monkeypatch, not_asked=("tyres", "unknown"), **more)
    r = ask(MIXED, buddies=Buddies([ENGINE, TYRES]))
    assert len([line for line in r.missing if line.startswith("Tyres Buddy") and "may not use more buddies" in line]) == 1
    assert "unknown" not in render_turn(r) and "Tyres Buddy" in render_turn(r)


# --- a port or a model that stops itself, and one that hangs ----------------------------------------------------------

PORTS = [("memory", name) for name in ("search", "recent_turns", "files", "summaries", "open_evidence", "record_disclosure")]
PORTS += [("buddies", name) for name in ("offers", "interface", "binding", "call_tool", "record_route", "tool_calls")]
PORTS += [("embedder", "embed"), ("router", "suggest")]
PORTS += [("model", job) for job in ("plan", "rerank", "confirm", "buddy", "answer", "compose", "manager", "agent", "all")]


@pytest.mark.parametrize("port, name", PORTS)
def test_a_call_that_is_cancelled_from_inside_never_takes_the_request_down(port, name):
    """As a client library does whose own task was stopped."""
    async def cancelled(*args, **kw):
        raise asyncio.CancelledError
    turns = [Turn(f"t{n}", n, "user" if n % 2 else "assistant", f"turn {n}", 1) for n in range(1, 30)]
    chat = Session(1, model=MODEL, chat=ChatRef("brain", "c1", 29, ("doc-1",)))
    plan = {"facts": [], "subtasks": [*PLAN["subtasks"], AGENTS["subtasks"][0] | {"id": "c"}]}
    for message, split in ((MEETING, False), (CHECK, False), (MIXED, False), (HOST_ASK, False), (TASK, True)):
        jobs = {"all": ("plan", "rerank", "confirm", "buddy", "answer", "compose", "manager", "agent")}.get(name, (name,))
        ports = {"memory": Memory(GARAGE, turns), "buddies": Buddies([ENGINE, HOST]), "embedder": Embedder(),
                 "router": Only(jobs if port == "model" else (), cancel, plan=plan, confirm=BOTH[:1])}
        if port != "model":
            setattr(ports[port], name, cancelled)
        r = asyncio.run(handle_request(message, chat, split=split, **ports))
        assert r.answer and r.status in ("ok", "failed"), (message, r)
        assert r.status == "ok" or port == "model" and name in ("buddy", "answer", "all"), "only without a model there is no answer"


class _Skipping(selectors.SelectSelector):
    """Never waits: when nothing is ready, the clock of its loop jumps to the next timer."""

    def select(self, timeout=None):
        ready = super().select(0)
        if not ready and timeout:
            self.loop.now += timeout
        return ready


class SkippingLoop(asyncio.SelectorEventLoop):
    """A minute of waiting takes no time in here."""

    def __init__(self):
        self.now, selector = 0.0, _Skipping()
        selector.loop = self
        super().__init__(selector)

    def time(self):
        return self.now


@pytest.mark.parametrize("message", [CHECK, "and for CAR-09?"])
def test_general_chat_still_answers_when_the_picked_buddy_hangs_and_the_others_are_slow(message):
    def slow(port, seconds, *names):
        """The port, with these calls taking that long."""
        for name in names:
            async def call(*args, inner=getattr(port, name), **kw):
                await asyncio.sleep(seconds)
                return await inner(*args, **kw)
            setattr(port, name, call)
        return port
    turns = [Turn("t1", 1, "user", CHECK, 0, "engine"),
             Turn("t2", 2, "assistant", "90 degrees.", 0, "engine", ("engine",), memory_spaces=())]
    chat = Session(1, model=MODEL, chat=ChatRef("brain", "c1", 2))
    buddies = slow(slow(Buddies([ENGINE]), 4, "offers", "record_route", "tool_calls"), 3600, "call_tool")
    memory = slow(Memory(GARAGE, turns), 2, "recent_turns", "search", "files", "record_disclosure")
    with asyncio.Runner(loop_factory=SkippingLoop) as runner:
        r = runner.run(handle_request(message, chat, router=slow(Router(), 4, "chat"), memory=memory, buddies=buddies,
                                      embedder=slow(Embedder(), 4, "embed"), split=False, clock=runner.get_loop().time))
    assert r.route.chosen == "engine" and r.path == "general" and r.status == "ok" and "Here is the answer" in r.answer
    assert 40 < r.seconds <= 60 and "Engine Buddy: The buddy took too long" in " ".join(r.missing)


# --- a split task: who did what, and what the agents are told -----------------------------------------------------------

def test_general_chat_counts_among_those_who_answered_only_when_it_did():
    mixed = [ask(MIXED, **engine(router=Router(confirm=BOTH[:1], off=off))).buddies for off in ([], ["answer"])]
    assert mixed == [("engine", GENERAL), ("engine",)]


def test_the_route_row_of_a_split_task_names_a_chosen_buddy_and_general_chat_beside_it():
    buddies = Buddies([ENGINE])
    r = ask(TASK, buddies=buddies, router=Router(plan=PLAN), split=True)
    assert [d.chosen for d in buddies.routes] == ["engine"] == [r.route.chosen] and r.buddies == ("engine", GENERAL)
    alone = ask(TASK, buddies=Buddies([ENGINE]), router=Router(plan=PLAN, off=["agent"]), split=True)
    assert alone.buddies == ("engine",), "no agent did a part"
    none = ask(TASK, buddies=Buddies([ENGINE]), router=Router(plan=AGENTS), split=True)
    assert (none.route.chosen, none.route.method, none.buddies) == (None, "general", ())


def test_a_part_that_needed_a_stronger_model_is_named():
    class Weak(Router):
        async def chat(self, messages, *, difficulty, **kw):
            weak = self.job(messages[0]["content"]) == "agent" and "report of b" in messages[-1]["content"] and difficulty != "hard"
            call = await super().chat(messages, difficulty=difficulty, **kw)
            return replace(call, text="", error="HTTP 500: secret host") if weak else call
    plan = {"facts": [], "subtasks": [s | {"instruction": f"write the report of {s['id']}"} for s in AGENTS["subtasks"]]}
    r = ask(TASK, router=Weak(plan=plan), split=True)
    named = [note for note in r.notes if "stronger model" in note]
    assert len(named) == 1 and '"Part b"' in named[0] and "secret" not in render_turn(r) and r.missing == []


def test_a_second_try_with_the_same_label_is_no_news():
    failed = []

    async def fail_once():
        if not failed:
            failed.append("once")
            return CallResult("", error="HTTP 500")
    r = ask(TASK, router=Only(["agent"], fail_once, plan=AGENTS), split=True)
    assert sorted(len(x.attempts) for x in r.run.records.values()) == [1, 2] and r.notes == r.missing == []
