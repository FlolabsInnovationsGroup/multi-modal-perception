"""A package says what it could not read and what it may not give, so that "nothing found" is never said
when it is not true. And its label is the highest of all that is in it."""
from __future__ import annotations

import json
from dataclasses import replace

import pytest

from floorch import prompts
from floorch.contracts import (
    D0, D1, D2, D3, ContextPackage, FileRef, MemoryUnavailable, ModelInfo, Original, Summary, Turn, highest_class,
)
from floorch.memory import build_context
from floorch.memory.budget import tokens_of
from floorch.memory.router import NOT_SO_SURE

from .memory_fakes import (
    EXTERNAL, EXTERNAL_D1, LOCAL, WEBSITE, FakeMemory, Row, ScriptedRouter, buddy, chat_with, main_scope, run, settings,
)

ATLAS = "What did the team decide about the Atlas project?"


def build(question, *, memory=None, router=None, scope=None, model=EXTERNAL, chat=None, **kw):
    return run(build_context(question, scope or main_scope(), model, chat, memory=memory or FakeMemory(),
                             router=router or ScriptedRouter(), **kw))


def said(package):
    return " ".join(prompts.package_gaps(package))


# --- what could not be read -----------------------------------------------------------------------------

def test_an_index_that_is_down_is_said_and_one_that_works_is_not():
    memory = FakeMemory()
    memory.down = {"knowledge"}
    package = build(ATLAS, memory=memory)
    assert package.unread == ["knowledge"] and "knowledge files could not be searched" in said(package)
    assert build(ATLAS).unread == [] and said(build(ATLAS)) == ""


def test_an_index_that_answered_only_in_part_is_said_as_such():
    class Flaky(FakeMemory):
        async def search(self, index, query, way, scope, **kw):
            if (index, way) == ("memories", "keyword"):
                raise MemoryUnavailable("down")
            return await super().search(index, query, way, scope, **kw)
    assert build(ATLAS, memory=Flaky()).unread == ["memories:part"]


@pytest.mark.parametrize("method, code", [("recent_turns", "turns"), ("summaries", "summaries"), ("files", "files")])
def test_a_chat_that_cannot_be_read_is_said(method, code):
    memory = FakeMemory()
    chat = chat_with(memory, 40, attachments=("doc-1",), data_class=D1, text="turn {n} " + "about the weather " * 200)
    memory.fail = {method}
    package = build(ATLAS, memory=memory, chat=chat)
    assert code in package.unread and "could not be read" in said(package)


def test_a_disclosure_that_cannot_be_written_is_said_and_nothing_else_is_given():
    memory = FakeMemory()
    memory.fail = {"record_disclosure"}
    package = build(ATLAS, memory=memory)
    assert package.items == [] and package.unread == ["disclosure"] and "may not be used" in said(package)


def test_a_buddy_whose_user_switched_memory_off_is_said():
    package = build("When is the calculus exam?", scope=buddy(memory_on=False))
    assert "memory_off" in package.unread and "switched off" in said(package)


def test_the_fallbacks_that_only_lower_the_quality_stay_in_the_log():
    memory, router = FakeMemory(), ScriptedRouter()
    memory.embed_down, router.error = True, {"plan", "rerank"}
    package = build(ATLAS, memory=memory, router=router)
    assert {"plan", "rerank", "embed"} <= set(package.log.fallbacks) and package.unread == [] and package.items


def test_every_code_has_its_words_and_an_unknown_one_adds_nothing():
    package = ContextPackage(unread=[*prompts.UNREAD, "never heard of"], log=build(ATLAS).log)
    assert len(prompts.package_gaps(package)) == len(prompts.UNREAD) and prompts.package_gaps(None) == []


# --- what fits, but may not be given -----------------------------------------------------------------------

@pytest.mark.parametrize("question, model, reason", [
    ("Which physio does Maya see for her ankle on Tuesdays?", EXTERNAL_D1, "model_path"),
    ("How much is in the savings account?", EXTERNAL, "private_only"),
    ("What did the blood test show?", EXTERNAL, "over_ceiling")])
def test_what_fits_the_question_but_may_not_be_given_is_counted_and_said(question, model, reason):
    package = build(question, model=model)
    assert package.withheld == {reason: 1} and "the question was left out, because it" in said(package)
    assert not any(word in said(package) for word in ("physio", "9000", "iron"))


def test_a_row_that_fits_less_than_what_was_given_is_not_said():
    package = build(ATLAS)                 # the private savings row names the Atlas project too
    assert "m-savings" not in [i.id for i in package.items] and package.log.item_ids and package.withheld == {}


def test_a_row_that_has_nothing_to_do_with_the_question_is_not_said():
    package = build("What is the leave policy for annual leave?", model=EXTERNAL_D1)
    assert package.withheld == {} and "k-leave" in [i.id for i in package.items]


def test_a_local_model_path_gets_the_rows_themselves():
    package = build("Which physio does Maya see for her ankle on Tuesdays?", model=LOCAL)
    assert package.withheld == {} and "m-ankle" in [i.id for i in package.items]


def test_a_room_or_a_visitor_is_not_told_that_more_exists():
    package = build("What did the blood test show?")
    assert said(package)
    for reader in ("room_bot", "website"):
        package.log.reader = reader
        assert said(package) == ""
    assert build("What does the salary band policy say?", scope=WEBSITE).log.reader == "website"


# --- the label ------------------------------------------------------------------------------------------------

def test_an_opened_original_gives_its_label_to_the_item_and_the_package():
    memory = FakeMemory()
    memory.originals["msg:exam"] = Original("The exam is on 14 January. I failed it last year.", D2)
    package = build("When is the calculus exam?", memory=memory)
    item = next(i for i in package.items if i.id == "m-exam")
    assert "failed" in item.original and item.data_class == D2 and package.data_class == D2


@pytest.mark.parametrize("label, expected", [(D0, D1), (D2, D2), (None, D2)])
def test_turns_and_summaries_count_for_the_label(label, expected):
    memory = FakeMemory([Row("knowledge", "k", "Annual leave is 25 days.", D1)])
    chat = chat_with(memory, 12, data_class=label)
    assert build("How many days of annual leave are there?", memory=memory, chat=chat).data_class == expected
    chat = chat_with(memory, 40, data_class=D0, text="turn {n} " + "about the weather " * 200)
    memory.summary_rows["c1"] = [Summary("s1", "the talk so far", 1, 20, data_class=label)]
    package = build("How many days of annual leave are there?", memory=memory, chat=chat)
    assert package.history.summaries and package.data_class == expected


@pytest.mark.parametrize("meta, areas", [
    ({"role": "assistant", "memory_spaces": ("home",)}, ("home",)), ({"role": "assistant"}, None),
    ({"role": "assistant", "memory_spaces": "home"}, None), ({"role": "user"}, ()), ({"role": "", "memory_spaces": ()}, ())])
def test_an_older_answer_that_is_found_again_brings_its_memory_areas_with_it(meta, areas):
    memory = FakeMemory([Row("history", "h1", "The anniversary dinner is on 16 January.", D1, chat_id="c1", meta={"seq": 3, **meta})])
    chat = chat_with(memory, 40, data_class=D0, text="turn {n} " + "about the weather " * 200)
    memory.turns["c1"] = [replace(t, memory_spaces=()) for t in memory.turns["c1"]]
    look_back = json.dumps({"indexes": ["history"], "spaces": [], "queries": [], "needs_history": True})
    package = build("What did you say earlier about the anniversary dinner?", memory=memory, chat=chat,
                    router=ScriptedRouter(plan=look_back))
    assert [i.id for i in package.items] == ["h1"] and package.memory_spaces == areas


def test_nothing_in_the_package_means_no_label():
    assert ContextPackage().data_class is None and highest_class([]) is None and highest_class([D0, None]) == D2


@pytest.mark.parametrize("label, reaches", [("D2", False), ("2", False), ([2], False), (2.0, False), (None, False), ("D1", True), (1, True)])
def test_a_label_in_any_spelling_is_read_or_counts_as_personal(label, reaches):
    memory = FakeMemory()
    chat = chat_with(memory, 2)
    memory.turns["c1"] = [Turn("t1", 1, "user", "hello", D0), Turn("t2", 2, "assistant", "the blood test", label)]
    memory.summary_rows["c1"] = []
    package = build(ATLAS, memory=memory, chat=chat, model=EXTERNAL_D1)
    assert ("t2" in package.history.recent_ids) is reaches and package.history.left_out == (0 if reaches else 1)


def test_rows_of_a_wrong_shape_are_not_turns():
    memory = FakeMemory()
    chat = chat_with(memory, 1, data_class=D0)
    memory.turns["c1"] += [Turn("t9", 9, "user", None, D0), Turn(None, 8, "user", "x", D0), Turn("t7", 7, 5, "x", D0)]
    assert build(ATLAS, memory=memory, chat=chat).history.recent_ids == {"t-1"}


# --- limits ------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("usable_every", [0, 8])
def test_a_long_chat_is_not_read_to_its_start(usable_every):
    memory = FakeMemory([])
    chat = chat_with(memory, 4000)
    memory.turns["c1"] = [Turn(f"t{n}", n, "user", "hi", D0 if usable_every and n % usable_every == 0 else D2) for n in range(1, 4001)]
    build(ATLAS, memory=memory, chat=chat, model=EXTERNAL_D1, settings=settings(history_max_pages=10))
    assert 1 <= len(memory.turn_reads) <= 10


@pytest.mark.parametrize("window", [2000, 8000, 32000])
def test_the_rerank_prompt_fits_the_window_of_the_model_path(window):
    text = " ".join(f"word{n}" for n in range(600))
    memory = FakeMemory([Row("knowledge", f"k{n}", f"Atlas project note {n} {text}", D1) for n in range(40)])
    router = ScriptedRouter()
    package = build(ATLAS, memory=memory, router=router, model=ModelInfo("m", window, max_data_class=D2), settings=settings(k_default=40))
    sizes = [tokens_of(prompts.RERANK_SYSTEM) + tokens_of(c["raw"]) for c in router.calls if c["job"] == "rerank"]
    assert sizes and max(sizes) + 900 <= window
    assert package.token_estimate <= package.ceiling_tokens and package.log.numbers["reranked"] > 0


def test_a_caller_can_only_shorten_the_time():
    memory = FakeMemory()
    memory.hang = {"search"}
    package = build(ATLAS, memory=memory, time_limit_s=0.6)
    assert package.log.total_ms < 1500 and package.log.out_of_time and "ran out of time" in said(package)
    assert build(ATLAS, time_limit_s=0.0).unread == ["time"]


# --- "nothing needs looking up" ------------------------------------------------------------------------------------

NOTHING = json.dumps({"indexes": [], "spaces": [], "queries": [], "needs_history": False})


@pytest.mark.parametrize("question", ["When is our vendor review for Atlas?", "Who paid invoice INV-2031 to Northwind back then?",
                                      "What happened with the vendor on 20 February?", "What did we say earlier about the vendor?"])
def test_a_question_that_names_something_is_looked_up_whatever_the_model_says(question):
    package = build(question, router=ScriptedRouter(plan=NOTHING))
    assert package.log.plans[0]["note"] == NOT_SO_SURE and package.log.counts


def test_a_general_question_is_not():
    package = build("How does a rocket engine work in a vacuum?", router=ScriptedRouter(plan=NOTHING))
    assert package.log.plans[0]["indexes"] == [] and package.log.counts == {}


def test_when_that_search_finds_nothing_either_it_ends_after_one_round():
    package = build("What should we cook for our dinner guests tonight?", router=ScriptedRouter(plan=NOTHING), memory=FakeMemory([]))
    assert package.log.rounds == 1 and package.items == []


def test_a_file_above_the_model_path_counts_for_no_label():
    memory = FakeMemory([])
    chat = chat_with(memory, 1, attachments=("d",), data_class=D0)
    memory.file_rows["c1"] = [FileRef("d", "payslip.pdf", D3), FileRef("e", "menu.pdf", D0)]
    package = build(ATLAS, memory=memory, chat=chat)
    assert [f.name for f in package.files] == ["menu.pdf"] and package.data_class == D0
