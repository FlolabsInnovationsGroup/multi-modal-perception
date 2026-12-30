"""The one count of tokens and the one way to wait."""
from __future__ import annotations

import asyncio
import random

import pytest

from floorch import tokens
from floorch.timing import CallCancelled, within
from floorch.tokens import end_of, estimate_tokens, start_of, trim_to_tokens, use_counter

# What a real tokenizer (Llama 3) gives for these, measured offline. The estimate must not be far below it.
MEASURED = [("The coach said that the group should rest on Tuesday and come back on Wednesday with clean shoes. ", 19),
            ("2027-01-04,A-17,58,412.5,0.83,ok\n2027-01-05,A-17,61,398.0,0.79,ok\n", 44),
            ("| A-17 | 58 bpm | 412.5 | 0.83 |\n| A-09 | 61 bpm | 398.0 | 0.79 |\n", 38),
            ("7f3a9c2e41bd 0c9e77a1f5d2 e1b0c44298fc 1c149afbf4c8 996fb92427ae\n", 45),
            ("\u06a9\u0648\u0686 \u0646\u06d2 \u06a9\u06c1\u0627 \u06a9\u06c1 \u06af\u0631\u0648\u067e \u06a9\u0648 \u0645\u0646\u06af\u0644 \u06a9\u0648 \u0622\u0631\u0627\u0645 \u06a9\u0631\u0646\u0627 \u0686\u0627\u06c1\u06cc\u06d2 ", 30),
            ("\u6559\u7ec3\u8bf4\u5c0f\u7ec4\u5e94\u8be5\u5728\u661f\u671f\u4e8c\u4f11\u606f", 13)]


@pytest.mark.parametrize("text, real", MEASURED)
def test_the_estimate_is_never_far_below_the_real_count(text, real):
    assert 0.8 * real <= estimate_tokens(text) <= 2 * real


def test_a_cut_text_keeps_its_ends_and_its_budget():
    rnd = random.Random(1)
    for _ in range(400):
        text = "".join(rnd.choice("abcdefgh ABC 0123456789 ,.;|\n\u00e9\u0634\u0939\u6559\U0001f389") for _ in range(rnd.randint(0, 400)))
        budget = rnd.randint(0, 120)
        first, last, cut = start_of(text, budget), end_of(text, budget), trim_to_tokens(text, budget)
        assert text.startswith(first) and text.endswith(last) and estimate_tokens(first) <= budget >= estimate_tokens(last)
        assert estimate_tokens(cut) <= budget + 1 and (cut == text or estimate_tokens(text) > budget)
    assert estimate_tokens("") == 0 and trim_to_tokens("one two three", 0) == ""


def test_a_server_can_hand_in_its_own_count():
    try:
        use_counter(lambda text: len(text.split()))
        assert estimate_tokens("one two three") == 3 and len(start_of("one two three four", 2).split()) == 2
        for broken in (lambda text: 1 / 0, lambda text: "many", lambda text: -1, lambda text: True):
            use_counter(broken)
            assert estimate_tokens("one two three") == tokens._estimate("one two three")
    finally:
        use_counter(None)


def test_a_wait_ends_and_a_call_that_cancels_itself_is_a_failed_call():
    async def cancels_itself():
        raise asyncio.CancelledError

    async def main():
        with pytest.raises(TimeoutError):
            await within(lambda: asyncio.sleep(5), 0.01)
        with pytest.raises(TimeoutError):
            await within(lambda: pytest.fail("never started"), 0)
        with pytest.raises(CallCancelled):
            await within(cancels_itself, 1)
        waiting = asyncio.create_task(within(lambda: asyncio.sleep(5), 9))
        await asyncio.sleep(0)
        waiting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiting
    asyncio.run(main())
