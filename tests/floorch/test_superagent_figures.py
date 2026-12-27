"""The number check: a figure in a written answer has to come from the texts it was written from."""
from __future__ import annotations

import pytest

from floorch.settings import DEFAULTS
from floorch.superagent.figures import made_up

GIVEN = ["How is A-17, and what may a hotel cost?",
         "The EEG fatigue index of A-17 was 2.1 SD above baseline on 21 December.",
         "Resting heart rate 58 bpm, 6 above the 14-day mean, variability -18 percent. A hotel may cost 1,250 euros, booked by "
         "2026-12-24, and 1 receipt is missing. Start with three easy days, then add ten percent a day. The pay is 620 euros a month."]


def wrong(text):
    return made_up(text, GIVEN, DEFAULTS.superagent.units)


@pytest.mark.parametrize("text", [
    "A-17: 2.1 SD above baseline on 21 December, heart rate 58 bpm, 6 bpm above the 14-day mean.",
    "On the 21st of December (21/12): 2.1 SD.", "Heart rate: 58 bpm (+6 vs. the 14-day mean).", "Variability is 18 percent lower, -18 %.",
    "Two findings: (1) 2.1 SD (2) 58 bpm.", "The 2 buddies agree. Step 1: rest. Step 2: test again.", "Dated 21 December 2026: 2.1 SD.",
    "On Dec 21 the index was 2.10 SD, or 2.1 standard deviations.", "58 beats per minute for A17",
    "Start with 3 easy days, then add 10% a day.", "58 bpm, 6 beats over the mean.", "You earn 620 euros per month.",
    "A hotel may cost 1250 euros, by 24 December 2026 [2].", "1. Fatigue: 2.1 SD\n2. Heart rate: 58bpm", "You may rest 14 days.",
])
def test_what_the_parts_say_may_be_worded_freely(text):
    assert wrong(text) == set()


@pytest.mark.parametrize("text, figure", [
    ("The index was 9.9 SD.", "9.9"), ("The index was 21 SD above baseline.", "21"),            # the 21 of a date
    ("Resting heart rate 17 bpm.", "17"), ("A-18 has recovered.", "a18"),                       # the 17 of an id
    ("Resting heart rate 2.1 bpm.", "2.1"), ("Fatigue 58 SD.", "58"),                           # with the wrong unit
    ("Booked by 25 December.", "25"), ("Booked by 12 December.", "12"), ("It costs 12,500 euros.", "12500"),
    ("You earn 620 euros a week.", "620"), ("It costs 1,250 dollars.", "1250"), ("Resting heart rate 6 bpm.", "6"), ("6 receipts are missing.", "6"),
    ("Variability rose by 18 percent.", "18"), ("The index was -2.1 SD.", "2.1"), ("Booked by 24 November.", "november"),
])
def test_a_slip_is_found(text, figure):
    assert wrong(text) == {figure}


def test_nothing_given_means_every_figure_is_made_up():
    assert made_up("It is 3 on 4 May.", [], ()) == {"3", "4", "may"} and made_up("No figures here.", [], ()) == set()
