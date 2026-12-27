"""What a buddy is asked: nothing of the message gets lost or made up on the way, and a short follow-up
goes back to the buddies that wrote the last answer."""
from __future__ import annotations

import json
import random
from dataclasses import replace

import pytest

from floorch.contracts import GENERAL, ROLE_ROUTE_CONFIRM, ChatRef, ModelInfo, Turn
from floorch.settings import DEFAULTS
from floorch.superagent import route
from floorch.superagent.routing import REGISTRY_DOWN, question_for
from floorch.superagent.runner import clearance, worded
from floorch.textutil import content_stems

from .superagent_fakes import FakeBuddies, FakeEmbedder, FakeMemory, FakeRouter, class_a, run, service, session, state, steps_json

STOP = DEFAULTS.retrieval.stopwords
CHAT = ChatRef("brain", "c1", turn_count=2)
ENGINE, TYRES = service("engine", ("check engine temperature",)), service("tyres", ("measure tyre pressure",))


def go(message, *, router=None, offers=(ENGINE, TYRES), turns=(), memory=None, buddies=None, **session_args):
    buddies = buddies or FakeBuddies(offers)
    memory = memory or FakeMemory(turns)
    decision, _, calls = run(route(message, session(chat=CHAT, **session_args), state(), buddies=buddies, router=router,
                                   embedder=FakeEmbedder(), memory=memory))
    return decision, calls, memory


def told(decision, message, offers=(ENGINE, TYRES)):
    """What each buddy is sent, by the same gate that the runner uses."""
    known = {o.manifest.id: o for o in offers}
    steps = [(s.buddy, s.ask, s.follows) for s in decision.steps] or [(decision.chosen, decision.ask or message, decision.follows)]
    return {buddy: worded(ask, follows, clearance(known[buddy]))[0] for buddy, ask, follows in steps if buddy}


def answered(text, *, by=(), asked="check engine temperature of CAR-17", both=False, label=0):
    return [Turn("m1", 1, "user", asked, data_class=label),
            Turn("m2", 2, "assistant", text, data_class=0, buddy_id=by[0] if len(by) == 1 and not both else None, buddies=tuple(by))]


# --- the confirm call says who, never what ------------------------------------------------------------

MESSAGE = ("Check the engine temperature of CAR-17, why is the tyre pressure of CAR-09 so low this week, "
           "and when is the next garage meeting?")


def given(decision):
    return " ".join([s.ask for s in decision.steps] + [decision.rest])


def test_a_careless_confirm_answer_loses_no_word_of_the_message():
    router = FakeRouter({ROLE_ROUTE_CONFIRM: steps_json(("engine", "temperature"), ("tyres", "tyre pressure"))})
    decision, calls, _ = go(MESSAGE, router=router)
    assert len(calls) == 1 and [s.buddy for s in decision.steps] == ["engine", "tyres"]
    assert decision.steps[1].ask == "why is the tyre pressure of CAR-09 so low this week"
    assert "garage meeting" in decision.rest


def test_whatever_the_confirm_model_answers_nothing_is_lost_or_added():
    rnd, typed = random.Random(5), set(content_stems(MESSAGE, STOP))
    vocabulary = MESSAGE.replace(",", "").replace("?", "").split() + ["export", "every", "salary", "CAR-99"]
    for _ in range(200):
        asks = [(buddy, " ".join(rnd.sample(vocabulary, rnd.randint(0, 9)))) for buddy in rnd.sample(["engine", "tyres"], rnd.randint(1, 2))]
        decision, _, _ = go(MESSAGE, router=FakeRouter({ROLE_ROUTE_CONFIRM: steps_json(*asks)}))
        assert set(content_stems(given(decision), STOP)) == typed, asks


def test_a_part_that_shares_a_word_with_a_buddy_can_be_left_to_general_chat():
    message = "Check the engine temperature. When is the engine workshop?"                  # by rule both could be the buddy's
    for rest in ("When is the engine workshop?", "the engine workshop"):
        decision, _, _ = go(message + " Not sure.", router=confirm(("engine", "Check the engine temperature"), rest=rest))
        assert decision.steps[0].ask == "Check the engine temperature" and "engine workshop" in decision.rest


def test_an_ask_may_be_worded_to_stand_alone():
    router = FakeRouter({ROLE_ROUTE_CONFIRM: steps_json(("engine", "Check the engine temperature of CAR-17 this week"))})
    decision, _, _ = go("Check the engine temperature of CAR-17, and when is the garage meeting this week?", router=router)
    assert decision.steps[0].ask == "Check the engine temperature of CAR-17 this week" and "garage" in decision.rest


def test_two_close_buddies_share_a_message_without_losing_a_word():
    twin = service("motor", ("check engine temperature",))
    router = FakeRouter({ROLE_ROUTE_CONFIRM: steps_json(("engine", "temperature"), ("motor", "engine"))})
    decision, _, _ = go("Please check the engine temperature before my trip", router=router, offers=(ENGINE, twin))
    assert [s.buddy for s in decision.steps] == ["engine", "motor"]
    assert all("before my trip" in s.ask for s in decision.steps) and decision.rest == ""


def test_nothing_of_the_part_left_to_general_chat_reaches_a_buddy():
    decision, _, _ = go('Check the engine temperature, and what does "my divorce papers" say about CASE-17?')
    assert [s.ask for s in decision.steps] == ["Check the engine temperature"] and "CASE-17" in decision.rest


def test_only_an_id_crosses_to_the_other_buddy_and_nothing_to_one_that_gets_the_question_only():
    ask = "Check the engine temperature of CAR-17 (call 0170 555123, 1,250 euros, 12.03.1988), and measure the tyre pressure"
    assert go(ask)[0].steps[1].ask == "measure the tyre pressure (CAR-17)"
    outside = replace(TYRES, manifest=replace(TYRES.manifest, klass="C"))
    assert go(ask, offers=(ENGINE, outside))[0].steps[1].ask == "measure the tyre pressure"


# --- follow-ups -----------------------------------------------------------------------------------------

@pytest.mark.parametrize("message", ["and for CAR-09?", "what about CAR-09?", "and the other one?", "and why?", "why?", "since when?",
                                     "and last week?", "what about next month?"])
def test_a_follow_up_goes_back_to_the_buddy_that_answered(message):
    decision, calls, _ = go(message, turns=answered("It is 92 degrees.", by=("engine",)), router=FakeRouter())
    assert (decision.method, decision.chosen, decision.steps) == ("intent", "engine", []) and calls == []
    assert "follow_up" in decision.note


@pytest.mark.parametrize("message", ["and when is the next garage meeting?", "Thanks!", "ok, great, thanks a lot",
                                     "What is the budget of the garage?"])
def test_a_new_question_or_small_talk_does_not(message):
    decision, _, _ = go(message, turns=answered("It is 92 degrees.", by=("engine",)))
    assert decision.chosen is None


def test_a_follow_up_that_matches_another_buddy_goes_there():
    assert go("and measure the tyre pressure", turns=answered("It is 92 degrees.", by=("engine",)))[0].chosen == "tyres"


@pytest.mark.parametrize("message, chosen", [("and tyres?", "tyres"), ("ok, that is great", None)])
def test_what_fits_another_buddy_or_is_small_talk_is_no_follow_up(message, chosen):
    decision = go(message, turns=answered("It is 92 degrees.", by=("engine",)))[0]
    assert (decision.chosen, "follow_up" in decision.note) == (chosen, False)


def test_a_buddy_picked_from_two_close_ones_gets_the_whole_message():
    twin = service("motor", ("check engine temperature",))
    router = FakeRouter({ROLE_ROUTE_CONFIRM: steps_json(("motor", "check temperature"))})
    decision, _, _ = go("Check the engine temperature, and is the engine temperature high?", router=router, offers=(ENGINE, twin))
    assert (decision.method, decision.chosen, decision.steps, decision.rest) == ("confirmed", "motor", [], "")


def test_a_short_reply_goes_to_the_buddy_that_asked():
    turns = answered("Which car do you mean?", by=("engine",), asked="check engine temperature")
    assert go("CAR-17", turns=turns)[0].chosen == "engine"
    assert go("CAR-17", turns=answered("It is 92 degrees.", by=("engine",)))[0].chosen is None
    assert go("What is INV-2031?", turns=turns)[0].chosen is None                     # a question is not a reply


ASKED = answered("Which car do you mean?", by=("engine",), asked="check engine temperature")


@pytest.mark.parametrize("reply", ["CAR-17", "CAR-17, thanks", "thanks, CAR-17", "CAR-17?", "Show me CAR-17", "Can you take CAR-17?", "Check CAR-17 please",
                                   "Let's take CAR-17", "do CAR-17 first", "I mean CAR-17", "the second one", "the blue one from Monday", "ok", "yes please"])
@pytest.mark.parametrize("router", [None, "none fits"])
def test_a_natural_reply_reaches_the_buddy_that_asked(reply, router):
    decision, _, _ = go(reply, turns=ASKED, router=confirm() if router else None)
    assert decision.chosen == "engine" and decision.rest == ""


@pytest.mark.parametrize("message", ["thanks!", "never mind", "forget it", "What is INV-2031?", "When does the garage open on Friday?",
                                     "forget it. when does the garage open on friday", "never mind, when does the garage open on friday"])
def test_what_ends_the_matter_or_asks_something_new_is_no_reply(message):
    assert go(message, turns=ASKED)[0].chosen is None


@pytest.mark.parametrize("message", ["CAR-17. And when does the garage open on Friday?", "CAR-17, and when does the garage open on Friday?",
                                     "It is CAR-17. when does the garage open on friday", "CAR-17\nWhen does the garage open on Friday?"])
@pytest.mark.parametrize("router", [None, "none fits"])
def test_a_reply_and_a_new_question_in_one_message_both_find_their_way(message, router):
    decision, _, _ = go(message, turns=ASKED, router=confirm() if router else None)
    assert [s.buddy for s in decision.steps] == ["engine"] and "CAR-17" in decision.steps[0].ask and "garage" not in decision.steps[0].ask
    assert "garage open on" in decision.rest and "CAR-17" not in decision.rest


# --- an answer that a buddy and general chat wrote together ------------------------------------------------

MIXED = answered("Engine: 92 degrees. FloBrain: on Friday.", by=("engine", GENERAL), both=True,
                 asked="Check the engine temperature of CAR-17, and when is the garage meeting?")


@pytest.mark.parametrize("message", ["And where is it?", "Where is it?", "And who is there?", "What about next year?"])
def test_a_follow_up_to_a_mixed_answer_is_in_doubt(message):
    decision, _, _ = go(message, turns=MIXED)
    assert ([s.buddy for s in decision.steps], decision.rest) == (["engine"], message)              # nobody to ask: both get it
    router = confirm(rest=message)
    decision, _, _ = go(message, turns=MIXED, router=router)
    assert decision.chosen is None
    earlier = json.loads(router.calls[0]["messages"][1]["content"])["earlier"]                       # it can see who answered what
    assert "engine temperature" in earlier["answered_by"]["engine"] and "garage meeting" in earlier["answered_by"][GENERAL]


def test_a_follow_up_to_a_mixed_answer_that_names_an_id_is_not():
    decision, calls, _ = go("and for CAR-09?", turns=MIXED, router=FakeRouter())
    assert (decision.chosen, decision.rest, calls) == ("engine", "", [])


# --- what the team agreed is known to the memory, whatever its subject is --------------------------------

@pytest.mark.parametrize("message", ["What did we agree on about the engine temperature check?", "did we decide on an engine temperature check"])
def test_a_question_about_what_was_agreed_is_in_doubt(message):
    assert [s.buddy for s in go(message)[0].steps] == ["engine"] and go(message)[0].rest == message
    assert go(message, router=confirm(rest=message))[0].chosen is None
    reader = class_a("engine", ("check engine temperature",), memory_read=("room",), opt_in=True)            # it can look for itself
    assert go(message, offers=(reader,))[0].rest == ""


def test_what_points_at_the_part_before_it_goes_where_that_part_goes():
    twin = service("motor", ("check engine temperature",))
    decision, _, _ = go("Check the engine temperature. And why? When is the garage meeting?", offers=(ENGINE, twin),
                        router=confirm(("motor", "Check the engine temperature."), rest="When is the garage meeting?"))
    assert [(s.buddy, "And why?" in s.ask) for s in decision.steps] == [("motor", True)] and "why" not in decision.rest
    decision, _, _ = go("Check the engine temperature of CAR-17. What about CAR-09 and CAR-11?", offers=(ENGINE, twin),
                        router=confirm(("motor", "Check the engine temperature of CAR-17."), rest=""))
    assert decision.chosen == "motor" and decision.steps == [] and decision.rest == ""                  # one buddy, the whole message
    decision, _, _ = go("Check the engine temperature of CAR-17. What about CAR-09 and CAR-11? When is the garage meeting?", offers=(ENGINE, twin),
                        router=confirm(("motor", "Check the engine temperature of CAR-17."), rest="When is the garage meeting?"))
    assert [(s.buddy, "CAR-11" in s.ask) for s in decision.steps] == [("motor", True)] and decision.rest == "When is the garage meeting?"


def test_an_id_that_general_chat_answered_is_not_handed_to_a_buddy():
    turns = answered("Engine: 92 degrees. FloBrain: it is paid.", by=("engine", GENERAL), both=True,
                     asked="Check the engine temperature, and is the invoice INV-2031 paid?")
    decision, _, _ = go("and why? is it bad for the engine temperature?", turns=turns)
    assert decision.chosen == "engine" and "INV-2031" not in repr(decision)


def test_who_asked_is_unsure_when_general_chat_wrote_a_part():
    turns = answered("Engine: 92 degrees. FloBrain: which meeting do you mean?", by=("engine", GENERAL), both=True, asked="check engine temperature")
    decision, _, _ = go("the one on Friday", turns=turns)
    assert [s.buddy for s in decision.steps] == ["engine"] and decision.rest == "the one on Friday"


def test_a_polite_sentence_costs_no_second_answer():
    for polite in ("Thanks, that helps.", "Interesting.", "Nice work.", "Ok, understood.", "Wow, that was fast."):
        decision, _, _ = go(f"{polite} Check the engine temperature.", router=confirm(("engine", "Check the engine temperature"), rest=""))
        assert (decision.chosen, decision.rest, decision.steps) == ("engine", "", []), polite


def test_a_question_in_a_numbered_list_is_asked_once():
    decision, _, _ = go("1. check the engine temperature\n2. when is the garage meeting\n3. what is the engine budget of the garage")
    everything = " ".join([*(s.ask for s in decision.steps), decision.rest])
    assert everything.count("garage meeting") == everything.count("engine budget") == 1


def test_a_thanks_and_more_in_between_changes_nothing():
    turns = [*AFTER, *(Turn(f"m{n}", n, "user" if n % 2 else "assistant", text, 0) for n, text in enumerate(("thanks!", "You are welcome.", "great", "Good."), 3))]
    assert go("and for CAR-09?", turns=turns)[0].chosen == "engine"


def test_a_follow_up_to_a_combined_answer_goes_to_each_with_its_own_earlier_part():
    turns = answered("Engine: 92 degrees. Tyres: 2 bar.", by=("engine", "tyres"),
                     asked="Check the engine temperature and measure the tyre pressure of CAR-17")
    decision, calls, _ = go("and for CAR-09?", turns=turns, router=FakeRouter())
    assert [s.buddy for s in decision.steps] == ["engine", "tyres"] and calls == []      # no confirm call: it could not know
    sent = told(decision, "and for CAR-09?")
    assert all(ask.startswith("and for CAR-09?") for ask in sent.values())
    assert "engine temperature" in sent["engine"] and "tyre" not in sent["engine"] and "tyre pressure" in sent["tyres"]


@pytest.mark.parametrize("label", [1, 2, 3])
def test_an_earlier_message_above_the_ceiling_of_a_buddy_is_not_quoted_to_it(label):
    turns = answered("Engine: 92 degrees. Tyres: 2 bar.", by=("engine", "tyres"), label=label,
                     asked="Check the engine temperature and measure the tyre pressure of CAR-17")
    low = tuple(replace(o, ceiling=0) for o in (ENGINE, TYRES))
    for message in ("and for CAR-09?", "and measure the tyre pressure again?"):
        decision, _, _ = go(message, turns=turns, offers=low)
        sent = " ".join(told(decision, message, low).values())
        assert "engine" not in sent and "CAR-17" not in sent + given(decision) and "CAR-17" not in json.dumps(decision.to_dict())


def test_a_new_ask_that_points_back_takes_the_id_of_the_message_before():
    turns = answered("It is 92 degrees.", by=("engine",))
    assert told(go("and how is the tyre pressure?", turns=turns)[0], "and how is the tyre pressure?") == {
        "tyres": "and how is the tyre pressure? (CAR-17)"}
    decision = go("measure the tyre pressure", turns=turns)[0]                        # it points at nothing
    assert (decision.ask, decision.follows) == ("", ())


def test_one_message_can_hold_a_follow_up_and_a_new_question():
    decision, _, _ = go("Is that high? And when is the next garage meeting?", turns=answered("It is 92 degrees.", by=("engine",)))
    assert [s.buddy for s in decision.steps] == ["engine"] and "garage meeting" in decision.rest


@pytest.mark.parametrize("turns", [answered("It is on Friday."), answered("It is 92 degrees.", by=("gone",)),
                                   answered("It is 92 degrees.", by=("engine",)) + [Turn("m3", 3, "user", "hello")], []])
def test_without_a_buddy_to_go_back_to_general_chat_takes_it(turns):
    assert go("and for CAR-09?", turns=turns)[0].chosen is None


def test_the_chat_is_read_only_when_the_message_may_be_a_follow_up():
    assert go("When is the next garage meeting for the whole team?")[2].turn_scopes == []
    assert len(go("and for CAR-09?")[2].turn_scopes) == 1


def test_a_chat_that_cannot_be_read_only_costs_the_follow_up():
    class Broken(FakeMemory):
        async def recent_turns(self, *args, **kw):
            raise RuntimeError("secret store detail")
    decision, _, _ = go("and for CAR-09?", memory=Broken())
    assert decision.chosen is None and "secret" not in decision.note


# --- the Registry ------------------------------------------------------------------------------------------

@pytest.mark.parametrize("pinned", [None, "engine"])
def test_a_registry_that_is_down_is_in_the_decision(pinned):
    buddies = FakeBuddies([ENGINE])
    buddies.fail_offers = True
    decision, _, _ = go("check engine temperature", buddies=buddies, pinned=pinned)
    assert decision.note == REGISTRY_DOWN and decision.chosen == pinned


# --- in doubt: general chat gets it too, unless the confirm call says otherwise ---------------------------

def confirm_raw(text):
    return FakeRouter({ROLE_ROUTE_CONFIRM: text})


def confirm(*steps, rest=None):
    return confirm_raw(json.dumps({"steps": [{"buddy": b, "ask": a} for b, a in steps]} | ({} if rest is None else {"rest": rest})))


AFTER = answered("It is 92 degrees.", by=("engine",))


@pytest.mark.parametrize("router, buddies, rest", [
    (None, ["engine"], "is that high?"),                                       # nobody to ask: both get it
    (confirm(("engine", "is that high?"), rest=""), ["engine"], ""),
    (confirm(rest="is that high?"), [], ""), (FakeRouter({ROLE_ROUTE_CONFIRM: "no json"}), ["engine"], "is that high?")])
def test_a_follow_up_with_a_word_of_its_own_is_in_doubt(router, buddies, rest):
    decision, _, _ = go("is that high?", turns=AFTER, router=router)
    assert ([s.buddy for s in decision.steps] or ([decision.chosen] if decision.chosen else [])) == buddies
    assert decision.rest == rest


@pytest.mark.parametrize("label, shown", [(0, True), (2, False), (None, False)])
def test_the_confirm_call_sees_the_earlier_message_only_where_the_model_path_may(label, shown):
    turns = [Turn("m1", 1, "user", "check engine temperature of CAR-17", label), AFTER[1]]
    router = confirm(rest="is that high?")
    decision, _, _ = go("is that high?", turns=turns, router=router, model=ModelInfo("m", 32000, max_data_class=1))
    assert ("check engine temperature of CAR-17" in router.prompt_text()) is shown


@pytest.mark.parametrize("router", [None, confirm(("engine", "check engine temperature"), rest=""),
                                    confirm(("engine", "check engine temperature"), rest="the garage rules")])
def test_a_sentence_that_may_ask_is_kept_whatever_the_confirm_call_says(router):
    assert go("Check the engine temperature. And the garage rules.", router=router)[0].rest == "And the garage rules."


@pytest.mark.parametrize("router, rest", [(None, "The camp dates would help too."), (confirm(("engine", "check engine temperature"), rest=""), ""),
                                          (confirm(("engine", "check engine temperature"), rest="The camp dates would help too."), "The camp dates would help too.")])
def test_only_the_confirm_call_can_say_that_a_sentence_is_mere_background(router, rest):
    decision, _, _ = go("Check the engine temperature. The camp dates would help too.", router=router)
    assert (decision.rest, decision.chosen) == (rest, "engine") and bool(decision.steps) == bool(rest)


def test_a_clause_that_asks_for_something_else_is_not_swallowed_by_the_buddy():
    decision, _, _ = go("I have to check the engine temperature today, Priya asked me again what we decided about leave")
    assert [s.buddy for s in decision.steps] == ["engine"] and "what we decided about leave" in decision.rest


def test_a_part_that_points_at_the_one_before_it_stays_with_the_same_buddy():
    decision, _, _ = go("Check the engine temperature. Is that serious? When is the next garage meeting?")
    assert "Is that serious?" in decision.steps[0].ask and "garage meeting" in decision.rest


def test_the_id_of_another_part_is_not_added_to_what_is_about_the_user():
    decision, _, _ = go("Did I pay invoice INV-2031, and check my engine temperature")
    assert decision.steps[0].ask == "check my engine temperature"


def test_the_confirm_call_cannot_drop_a_question():
    decision, _, _ = go(MESSAGE, router=confirm(("engine", "engine temperature"), rest=""))
    assert "garage meeting" in decision.rest and "tyre pressure" in decision.rest


def test_a_buddy_is_found_by_meaning_inside_a_list_the_rules_cannot_cut():
    decision, _, _ = go("Check engine temperature, the yearly meeting of the whole garage team in the large hall is when "
                        "exactly this month, a new key for the big office door near the stairs behind the blue lamp post")
    assert [s.ask for s in decision.steps] == ["Check engine temperature"]
    assert "yearly meeting" in decision.rest and "new key" in decision.rest


def test_the_reply_goes_back_also_when_the_question_does_not_end_with_a_question_mark():
    asked = [Turn("m1", 1, "user", "check engine temperature"),
             Turn("m2", 2, "assistant", "Which car? Give its code, like CAR-17.", buddies=("engine",), buddy_id="engine", asks_back=True)]
    assert go("CAR-17", turns=asked)[0].chosen == "engine"


def test_after_a_shared_answer_the_one_buddy_is_told_what_it_follows():
    turns = answered("Engine: 92 degrees. FloBrain: on Friday.", by=("engine",), both=True,
                     asked="Check the engine temperature, and when is my divorce hearing?")
    decision, _, _ = go("and for CAR-09?", turns=turns)
    assert decision.chosen == "engine" and decision.steps == []
    assert told(decision, "and for CAR-09?") == {"engine": "and for CAR-09? (This follows on from: Check the engine temperature)"}
    assert "divorce" not in json.dumps(decision.to_dict()) + repr(decision) and go("and for CAR-09?", turns=AFTER)[0].ask == ""


@pytest.mark.parametrize("message", ["why not?", "since when?", "how do you know?"])
def test_a_follow_up_that_names_nobody_says_who_was_named_last(message):
    turns = [Turn("m1", 1, "user", "check engine temperature of CAR-17", 0), AFTER[1],
             Turn("m3", 3, "user", "and why?", 0, buddy_id="engine"), Turn("m4", 4, "assistant", "It is old.", 0, "engine", ("engine",))]
    decision, _, _ = go(message, turns=turns)
    assert decision.chosen == "engine" and "CAR-17" in told(decision, message)["engine"]


@pytest.mark.parametrize("message, chosen", [("and for CAR-09?", "engine"), ("When is the next garage meeting?", None)])
def test_a_server_may_store_the_message_before_it_asks_for_the_answer(message, chosen):
    before, after = go(message, turns=AFTER)[0], go(message, turns=AFTER + [Turn("m3", 3, "user", message)])[0]
    assert before.chosen == after.chosen == chosen and before.to_dict() == after.to_dict()


# --- a buddy that gets the question only ------------------------------------------------------------------

HEALTH = service("health", ("what did my blood test show",), klass="C", ceiling=3)
REMARKS = ["Omar was angry with me at work yesterday.", "Jana is getting a divorce.", "My sister moved in last week."]


@pytest.mark.parametrize("remark", REMARKS)
@pytest.mark.parametrize("answer", ["whole message", "question", "remark in the rest", "no json", None])
@pytest.mark.parametrize("order", ["{0} What did my blood test show?", "What did my blood test show? {0}"])
def test_a_class_c_buddy_never_gets_what_stands_beside_its_question(remark, answer, order):
    message, question = order.format(remark), "What did my blood test show?"
    router = {"whole message": confirm(("health", message), rest=""), "question": confirm(("health", question), rest=""),
              "remark in the rest": confirm(("health", question), rest=remark), "no json": confirm_raw("no json"), None: None}[answer]
    decision, _, _ = go(message, router=router, offers=(HEALTH, ENGINE))
    assert told(decision, message, (HEALTH, ENGINE)) == {"health": question} and decision.question_only == ("health",)


@pytest.mark.parametrize("remark", REMARKS)
def test_nor_does_it_when_the_message_holds_a_second_wish(remark):
    question, other = "What did my blood test show?", "When is the garage meeting?"
    for says in (confirm(("health", f"{remark} {question}"), rest=other), confirm(("health", question), rest=other), None):
        decision, _, _ = go(f"{remark} {question} {other}", router=says, offers=(HEALTH, ENGINE))
        assert [(s.buddy, s.ask) for s in decision.steps] == [("health", question)] and other in decision.rest
        assert decision.question_only == ("health",)


def test_a_class_c_buddy_gets_its_question_as_typed_when_nothing_stands_beside_it():
    decision, _, _ = go("What did my blood test show?", offers=(HEALTH,))
    assert (decision.chosen, decision.ask, decision.question_only) == ("health", "", ())


@pytest.mark.parametrize("remark", REMARKS)
def test_a_correction_to_a_class_c_buddy_sends_the_question_only(remark):
    decision, _, _ = run(route(f"{remark} What did my blood test show?", session(chat=CHAT), state(), buddies=FakeBuddies((HEALTH, ENGINE)),
                               router=None, embedder=None, correction="health"))
    assert (decision.method, decision.chosen, decision.ask, decision.question_only) == (
        "corrected", "health", "What did my blood test show?", ("health",))


def test_in_a_split_task_a_class_c_buddy_gets_the_users_own_question():
    message = "Jana is getting a divorce. What did my blood test show? Write a letter to the school about the trip."
    worded_by_manager = "Explain what the blood test shows. Background: Jana is getting a divorce."
    assert question_for(HEALTH, worded_by_manager, message, DEFAULTS) == "What did my blood test show?"
    assert question_for(ENGINE, worded_by_manager, message, DEFAULTS) == worded_by_manager
    assert question_for(HEALTH, "Something else entirely", message, DEFAULTS) == ""


def test_another_buddy_gets_what_was_told_also_when_general_chat_gets_it_too():
    message = "CAR-17 was in the rain all night. Check the engine temperature."
    for router in (None, confirm(("engine", "Check the engine temperature"), rest="CAR-17 was in the rain all night.")):
        decision, _, _ = go(message, router=router)
        assert "in the rain all night" in decision.steps[0].ask and "in the rain" in decision.rest
