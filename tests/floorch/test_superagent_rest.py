"""A message that is only partly for a buddy: the other part goes to general chat, and each part
keeps what it is about."""
from __future__ import annotations

import asyncio
import json

import pytest

from floorch.client import CallResult
from floorch.contracts import BuddyManifest, BuddyOffer, Intent, RequestState, Session, ToolSpec
from floorch.superagent import route
from floorch.settings import DEFAULTS
from floorch.textutil import split_parts, stem, words


class Embedder:
    async def embed(self, texts):
        vocabulary = sorted({stem(w) for t in texts for w in words(t)})
        return [[float(v in {stem(w) for w in words(t)}) for v in vocabulary] for t in texts]


class Registry:
    def __init__(self, *offers):
        self.list = list(offers)

    async def offers(self, session):
        return self.list

    async def record_route(self, decision):
        pass


class Router:
    def __init__(self, steps=None, error=None):
        self.steps, self.error, self.calls = steps, error, 0

    async def chat(self, messages, **kw):
        self.calls += 1
        return CallResult(text="" if self.error else json.dumps({"steps": self.steps}), error=self.error)


def offer(id_, example):
    return BuddyOffer(BuddyManifest(id_, id_, klass="B", roles={"user": ()}, tools=(ToolSpec("chat"),),
                                    intents=(Intent("main", (example,)),)), user_roles=("user",))


ENGINE, TYRES = offer("engine", "check engine temperature"), offer("tyres", "measure tyre pressure")


def decide(message, router=None):
    return asyncio.run(route(message, Session(1), RequestState("r", "t"), buddies=Registry(ENGINE, TYRES), router=router,
                             embedder=Embedder()))[0]


def test_the_part_no_buddy_takes_is_left_to_general_chat():
    d = decide("Check the engine temperature, and when is the next garage meeting planned?")
    assert [s.buddy for s in d.steps] == ["engine"] and d.method == "composed"
    assert "garage meeting" in d.rest and "garage" not in d.steps[0].ask


def test_several_left_over_parts_stay_separate_and_none_is_lost():
    d = decide("Check the engine temperature. Also how much money is left, and when is the garage meeting?")
    assert [s.buddy for s in d.steps] == ["engine"]
    assert split_parts(d.rest, DEFAULTS.retrieval.stopwords) == ["how much money is left;", "when is the garage meeting?"]


def test_without_a_model_to_ask_background_goes_to_general_chat_too():
    d = decide("Check the engine temperature please. I need it for my long trip to the coast tomorrow.")
    assert [s.buddy for s in d.steps] == ["engine"] and d.rest == "I need it for my long trip to the coast tomorrow."


def test_nothing_is_left_when_every_part_has_a_buddy():
    d = decide("Check the engine temperature and measure the tyre pressure")
    assert [s.buddy for s in d.steps] == ["engine", "tyres"] and d.rest == ""


@pytest.mark.parametrize("router", [None, Router([{"buddy": "engine", "ask": "check the engine temperature of CAR-17"},
                                                  {"buddy": "tyres", "ask": "measure the tyre pressure"}])])
def test_a_part_keeps_the_id_it_is_about(router):
    d = decide("Check the engine temperature of CAR-17 and measure the tyre pressure", router)
    assert [("CAR-17" in s.ask) for s in d.steps] == [True, True]


def test_each_part_keeps_its_own_id():
    d = decide("Check the engine temperature of CAR-17 and measure the tyre pressure of CAR-20")
    assert "CAR-20" not in d.steps[0].ask and "CAR-17" not in d.steps[1].ask


def test_the_confirm_call_may_hand_a_part_back_to_general_chat():
    router = Router([{"buddy": "engine", "ask": "check the engine temperature"}])
    d = decide("Check the engine temperature and measure the tyre pressure", router)
    assert [s.buddy for s in d.steps] == ["engine"] and "tyre pressure" in d.rest and router.calls == 1


def test_the_log_says_only_that_something_was_left():
    d = decide("Check the engine temperature, and when is the next garage meeting planned?")
    assert d.to_dict()["rest"] is True and "garage" not in str(d.to_dict())
