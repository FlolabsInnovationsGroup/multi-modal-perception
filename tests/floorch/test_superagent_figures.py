"""The number check: a figure in a written answer has to come from the texts it was written from."""
from __future__ import annotations

import random

import pytest

from floorch.settings import DEFAULTS
from floorch.superagent.figures import made_up

GIVEN = ["The EEG fatigue index of A-17 was 2.1 SD above baseline on 21 December.",
         "Resting heart rate 58 bpm, 6 above the 14-day mean, variability -18 percent. A hotel may cost 1,250 euros, booked by "
         "2026-12-24, and 1 receipt is missing. Start with three easy days, then add ten percent a day. The pay is 620 euros a month."]
UNITS = DEFAULTS.superagent.units
JOINING = (*DEFAULTS.retrieval.stopwords, *DEFAULTS.superagent.after_numbers)


def wrong(text, given=GIVEN, asked="How is A-17, and what may a hotel cost?"):
    return made_up(text, given, UNITS, JOINING, asked)


@pytest.mark.parametrize("text", [
    "A-17: 2.1 SD above baseline on 21 December, heart rate 58 bpm, 6 bpm above the 14-day mean.",
    "On the 21st of December (21/12): 2.1 SD.", "Heart rate: 58 bpm (+6 vs. the 14-day mean).", "Variability is 18 percent lower, -18 %.",
    "Two findings: (1) 2.1 SD (2) 58 bpm.", "The 2 buddies agree. Step 1: rest. Step 2: test again.", "Dated 21 December 2026: 2.1 SD.",
    "On Dec 21 the index was 2.10 SD, or 2.1 standard deviations.", "58 beats per minute for A17",
    "Start with 3 easy days, then add 10% a day.", "58 bpm, 6 beats over the mean.", "You earn 620 euros per month.",
    "A hotel may cost 1250 euros, by 24 December 2026 [2].", "1. Fatigue: 2.1 SD\n2. Heart rate: 58bpm", "You may rest 14 days.",
    "With a resting rate of 58 the body still works hard.", "It was 58 on average.", "**58** bpm and **2.1 SD**", "Start with 3 days of rest.",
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
    ("Resting heart rate **58** mmHg.", "58"), ("Start with 3 easy weeks.", "3"), ("It costs 1,250 euros a night.", "1250"),
])
def test_a_slip_is_found(text, figure):
    assert wrong(text) == {figure}


# --- a number keeps its unit -----------------------------------------------------------------------------------

WORDED = [  # the part, honest rewordings, wrong ones
    ("The dose is 50 mg of iron a day, with 200 ml of water, for 6 weeks. The ferritin value was 9 ng/ml.",
     ["Take 50 milligrams a day for 6 weeks.", "The dose of 50 mg stays the same.", "A value of 9 suggests low iron stores."],
     ["Take 50 mcg a day.", "Take 50 \u00b5g a day.", "Take 50 units a day.", "Take 50 tablets a day.", "Take 50 mg of iron a week.", "Take 50 mg/kg.",
      "Drink 200 cups of water.", "Do it for 6 rest days.", "Ferritin was 9 mg/ml."]),
    ("There are 2,340 euros left. Hosting costs $1,180 a month, revenue was 2.3 million euros, and 78 signed up.",
     ["\u20ac2,340 are left.", "2,340 EUR remain.", "You pay 1,180 dollars every month.", "USD 1,180 per month", "Revenue: \u20ac2.3 million", "Revenue was 2,300,000 euros.",
      "78 people signed up."],
     ["$2,340 are left.", "\u00a32,340 are left.", "2,340 francs are left.", "\u20a92,340 are left.", "Hosting costs \u20ac1,180.", "Hosting costs $1,180 a year.",
      "Revenue was 2.3 billion euros.", "Revenue was 2.3 million dollars.", "Revenue was 2.3 euros.", "78 percent signed up."]),
    ("The run was 12 km in 1 hour 5 minutes; the pulse fell from 148 to 131 bpm. 3 of 14 athletes stopped, the second group starts at 16:30.",
     ["12 kilometres in 1 h 5 min", "The pulse was 131 bpm, down from 148 bpm.", "3 athletes stopped.", "Of 14 athletes 3 stopped.", "They start at 4:30 pm."],
     ["You ran 12 miles.", "You ran 12 km/h.", "You ran 12 laps.", "It fell from 148 watts.", "3 percent of them stopped.", "They wait 30 weeks.", "They start at 4:30 am."]),
    ("The office has 640 square metres and 2 meeting rooms. It is 38.2 \u00b0C in there at 9:00, and the lease is signed.",
     ["It has 640 m2.", "It has 640 m\u00b2 and 2 rooms.", "At 9 it is 38.2 degrees celsius.", "It opens at 9 am."],
     ["It has 640 square feet.", "It has 640 acres.", "It is 38.2 \u00b0F.", "It has 2 floors.", "It opens at 9 pm.", "You have 9 weeks."])]


@pytest.mark.parametrize("part, text, honest", [(part, text, honest) for part, fine, slips in WORDED for honest, texts in ((True, fine), (False, slips)) for text in texts])
def test_a_unit_may_be_left_out_or_named_otherwise_but_not_changed(part, text, honest):
    assert (wrong(text, [part]) == set()) is honest


def test_no_unit_passes_for_another_one_whether_the_list_knows_it_or_not():
    groups = [*UNITS, ("blobs", "blob"), ("mmhg",), ("volts", "volt")]
    for own in groups:
        part = [f"The value was 50 {own[0]} in spring."]
        for text in (*(f"In spring it was 50 {name}." for name in own), "It was 50 in spring.", "A value of 50 is fine."):
            assert wrong(text, part) == set(), (part, text)
        for other in groups:
            assert other is own or wrong(f"In spring it was 50 {other[0]}.", part) == {"50"}, (own, other)


def test_a_part_that_is_copied_word_for_word_always_passes():
    said, rnd = [s for part, fine, slips in WORDED for text in (part, *fine, *slips) for s in text.split(". ")] + GIVEN, random.Random(4)
    for _ in range(300):
        text = rnd.choice([". ", "\n", ", "]).join(rnd.sample(said, 4))
        assert wrong(text, [text]) == set(), text


# --- what only the user's message holds -----------------------------------------------------------------------------

@pytest.mark.parametrize("asked, part, text, figure", [
    ("Is alpha still 45 bpm?", "Alpha is 58 bpm.", "Yes, alpha is 45 bpm.", "45"),              # the part says otherwise
    ("Is alpha still 45 bpm?", "Alpha is 58 bpm.", "Yes, alpha is 45.", "45"), ("Is it still 45?", "Alpha is 58 bpm.", "It is 45.", "45"),
    ("Was it paid on 12 November?", "It was paid on 21 November.", "Yes, on 12 November.", "12"),
    ("Can I come at 10:00?", "The room is free from 14:00.", "Yes, at 10:00.", "10:00"),
    ("Was that in December 2025?", "It was in December.", "It was in December 2026.", "2026"),
    ("Did the 3 athletes finish the 10 km run?", "All finished in 62 minutes.", "All 3 athletes finished the 10 km run in 62 minutes.", None),
    ("Is room 12 free at 9?", "It is free from 14:00.", "Room 12 is free from 14:00.", None),   # a number that names something
    ("What is planned for 2027?", "A camp for 30 people.", "For 2027 a camp for 30 people.", None),
    ("What is planned for 2027?", "A camp on 3 May 2026.", "For 2027 a camp.", "2027"), ("How is A-23?", "The index is 2.1 SD.", "A-23 is at 2.1 SD.", None)])
def test_a_figure_of_the_users_own_may_be_repeated_unless_a_part_says_otherwise(asked, part, text, figure):
    assert wrong(text, [part], asked) == ({figure} if figure else set())


def test_nothing_given_means_every_figure_is_made_up():
    assert made_up("It is 3 on 4 May.", [], ()) == {"3", "4", "may"} and made_up("No figures here.", [], ()) == set()
