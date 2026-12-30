"""The number check on a written answer: every figure in it must come from the texts it was written from.

A model that words several answers into one can slip: a digit, a figure with the wrong unit, a value
built from the digits of an id, a fall that became a rise. This is a rule and no judgement. It is
strict, because a dropped answer costs little: the parts are then shown as they are.

  - an id ("A-17") counts as a whole, and its digits vouch for nothing else;
  - the numbers of a date ("21 December", "2026-12-21", "21/12") or a time ("23:30", "7 pm") vouch only for those;
  - a number keeps its unit. Whatever stands in the place of a unit is one, whether the list knows it or not: a currency
    sign in front, or the words right after the number, up to the first that only holds the sentence together. So "50 mg"
    is not "50 mcg", "$2,340" are not "2,340 euros" and "1 receipt" does not make "6 receipts". The list only says which
    names mean the same. A unit may be left out ("58 on average"). One may be added to a number that stands alone,
    and "6 above the mean" may be "6 bpm above the mean", but not "6 bpm";
  - a number keeps its sign: "-18 percent" may be "18 percent lower", but not "rose by 18 percent";
  - what only the user's message holds may be repeated, unless a part states another value of that kind. Asked
    whether it is still 45 bpm, an answer may not say 45 when the part says 58.

It cannot see two values that were swapped and share a unit, "above" that became "below", or a number
written as a word.
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from decimal import Decimal
from functools import lru_cache
from typing import Iterable, Optional, Sequence

from ..textutil import WORD_RE, stem, words

# 1,250 or 1250 or 12.5, but not the 2 in "m2"
NUMBER_RE = re.compile(r"(?<![^\W\d_])(?:\d{1,3}(?:,\d{3})+(?!\d)(?:\.\d+)?|\d+(?:\.\d+)?)")
SCALE_RE = re.compile(r"(?i:[^\S\n]?(thousand|million|mn|billion|bn))\b|([kKM])\b")      # "2.3 million", "10k", "2.3M"
SCALES = {"k": 3, "thousand": 3, "m": 6, "mn": 6, "million": 6, "bn": 9, "billion": 9}
DATE_RE = re.compile(r"(?<![\d/.])(?:(?P<y1>\d{4})-(?P<m1>\d{1,2})-(?P<d1>\d{1,2})"
                     r"|(?P<d2>\d{1,2})/(?P<m2>\d{1,2})(?:/(?P<y2>\d{2,4}))?"
                     r"|(?P<d3>\d{1,2})\.(?P<m3>\d{1,2})\.(?P<y3>\d{4}))(?![\d/])")
TIME_RE = re.compile(r"(?<![\d:.,])(\d{1,2})(?::(\d{2})(?![\d:])|(?=\s?[ap]\.?m\b))(?:\s?([ap])\.?m\b\.?)?", re.IGNORECASE)
YEAR_RE = re.compile(r"(?:19|20)\d\d")
MONEY = r"$\u00a2-\u00a5\u20a0-\u20cf"                    # the currency signs
NEXT_WORD_RE = re.compile(rf"(?:[^\S\n]|[-\u2010\u2011])?([%\u00b0{MONEY}]|[^\W\d_]+)")      # "58 bpm", "58bpm", "14-day"
IN_FRONT_RE = re.compile(rf"([{MONEY}]|\b[A-Z]{{3}})\s?$")                                   # "$2,340", "EUR 2,340"
AFTER_DAY_RE = re.compile(r"(?:st|nd|rd|th)?\.?\s+(?:of\s+)?([^\W\d_]+)")
BEFORE_RE = re.compile(r"(\d(?:st|nd|rd|th)?\.?\s+(?:of\s+)?)?([^\W\d_]+)[.,]?\s*$")        # the word before, and a day before that
LOOK_BACK = 24                         # how many characters before a number can matter: a month, a currency, a minus
SIGN_RE = re.compile(r"(?:(?<![\w.)])[-\u2212]|\bminus\s)$", re.IGNORECASE)
CLAUSE_END_RE = re.compile(r"[.;!?\n](?!\d)")
SHARED_RE = re.compile(r"\s*(?:to|and|or|(?:out )?of|[-\u2013/])\s*")     # "58 to 52 bpm", "3 of 14 tests": one unit for both
PER_RE = re.compile(r"(?:\s+of(?:\s+[^\W\d_]+){1,3}?)?\s*(?:/|\b(?:(?P<article>an?)|per|each|every)\s+)", re.IGNORECASE)
MARKUP_RE = re.compile(r"\*\*|__|`")
# Numbering, citation marks such as [1], and counts of the answer's own parts are not findings.
CITATION_RE = re.compile(r"\[\d+(?:\s*[,-]\s*\d+)*\]")
NUMBERING_RE = re.compile(r"^[ \t>*-]*\(?\d{1,2}[.)](?=\s)|(?<!\S)\(?\d{1,2}\)(?=\s)|\b(?:step|part|point|option|phase|stage)\s+\d{1,2}\b"
                          r"|\b\d{1,2}\s+(?:buddies|parts|answers|findings|results|sources|steps)\b", re.IGNORECASE | re.MULTILINE)
MONTHS = ("january", "february", "march", "april", "may", "june", "july", "august", "september", "october",
          "november", "december")
MONTH_NAMES = {name: month for month in MONTHS for name in (month, month[:3])} | {"sept": "september"}
ALSO_A_WORD = frozenset({"may", "march", "mar"})       # a month only when written with a capital
NUMBER_WORDS = {word: str(n) for n, word in enumerate(
    "zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen seventeen eighteen "
    "nineteen twenty".split())} | {"thirty": "30", "forty": "40", "fifty": "50", "sixty": "60", "hundred": "100"}
NUMBER_WORD_RE = re.compile(r"\b(?:" + "|".join(NUMBER_WORDS) + r")\b", re.IGNORECASE)
COMPARED = {"above": "above", "over": "above", "higher": "above", "more": "above",
            "below": "below", "under": "below", "lower": "below", "less": "below"}
DOWN_WORDS = frozenset({"below", "decline", "declined", "decrease", "decreased", "down", "drop", "dropped", "drops", "fall", "falls",
                        "fell", "fewer", "less", "loss", "lost", "lower", "minus", "negative", "reduced", "under"})


@dataclass(frozen=True)
class _Value:
    """One number as a text uses it."""
    phrase: tuple[str, ...] = ()       # what stands in the place of its unit: ("bpm",) or ("easi", "day"). () = nothing
    measure: Optional[str] = None      # the listed unit among those words
    after: Optional[str] = None        # the word that follows them
    per: frozenset[str] = frozenset()  # "a month", "/kg": what it is counted by
    label: Optional[str] = None        # the word before a number without a unit: "sprint 12"
    below: bool = False                # written with a minus
    down: bool = False                 # ... or in a clause that speaks of less


AT_THE_HOUR = _Value(("o",))           # "9:00" may be "at 9" or "9 o'clock", but not "9 weeks"


@dataclass
class _Figures:
    ids: set[str] = field(default_factory=set)
    days: set[str] = field(default_factory=set)
    months: set[str] = field(default_factory=set)
    years: set[str] = field(default_factory=set)
    times: set[int] = field(default_factory=set)       # in minutes since midnight
    values: dict[str, set[_Value]] = field(default_factory=dict)
    said: set[str] = field(default_factory=set)        # the stems of all words


@dataclass(frozen=True)
class _Vocabulary:
    """How the words around a number are read."""
    units: dict[str, str]              # each name of a unit -> the first name in its group
    unit_re: re.Pattern[str]           # any of those names, the longest first: "beats per minute" before "beats"
    joining: frozenset[str]            # words that only hold a sentence together
    endings: tuple[str, ...]           # ... and how others end that may do so

    def word_at(self, text: str, at: int) -> Optional[tuple[str, bool, int]]:
        """The word at this place, whether it is a listed unit, and where it ends. A unit goes by its first name, any
        other word by its stem. None at a joining word, at a sign and at the end."""
        unit = self.unit_re.match(text, at)
        if unit:
            return self.units[unit.group(1).lower()], True, unit.end()
        word = NEXT_WORD_RE.match(text, at)
        return None if word is None or word.group(1).lower() in self.joining else (stem(word.group(1)), False, word.end())

    def phrase_at(self, text: str, at: int) -> tuple[tuple[str, ...], Optional[str], int]:
        """What stands in the place of a unit, the listed unit in it, and where it ends. A word like "signed" or "meeting"
        belongs to it only when another word follows: "2 meeting rooms", but not "78 signed up"."""
        phrase, waiting, measure, end = (), (), None, at
        while (word := self.word_at(text, at)) is not None:
            name, listed, stop = word
            waiting = (*waiting, name)
            if listed or not text[at:stop].lower().endswith(self.endings):
                phrase, waiting, end = (*phrase, *waiting), (), stop
                measure = measure or (name if listed else None)
            at = stop
        return phrase, measure, end


@lru_cache(maxsize=4)
def _vocabulary(units: tuple[tuple[str, ...], ...], joining: tuple[str, ...]) -> _Vocabulary:
    names = {name: group[0] for group in units for name in group}
    either = "|".join(re.escape(name) for name in sorted(names, key=len, reverse=True)) or r"(?!)"
    return _Vocabulary(names, re.compile(rf"(?:[^\S\n]|[-\u2010\u2011])?({either})(?![^\W\d_])", re.IGNORECASE),
                       frozenset(w for w in joining if not w.startswith("-")), tuple(w[1:] for w in joining if w.startswith("-")))


def made_up(written: str, given: Iterable[str], units: Sequence[Sequence[str]], joining: Sequence[str] = (), asked: str = "") -> set[str]:
    """The figures of the written answer that the given texts do not hold. `units` are groups of names for the same unit,
    `joining` the words that may follow a number without being its unit ("-ed" stands for all that end like that), and
    `asked` is the user's message."""
    known, claimed, own = _Figures(), _Figures(), _Figures()
    vocabulary = _vocabulary(tuple(map(tuple, units)), tuple(joining))
    for text in given:
        text = MARKUP_RE.sub("", text or "")
        _read(_in_digits(text), known, vocabulary)
        known.said.update(map(stem, words(text)))
    _read(NUMBERING_RE.sub(" ", CITATION_RE.sub(" ", MARKUP_RE.sub("", written))), claimed, vocabulary)
    wrong = _unheld(claimed, known, own)
    if asked and (wrong or claimed.years):       # a long message is read only when it can change something
        _read(_in_digits(asked), own, vocabulary)
        wrong = _unheld(claimed, known, own)
    return wrong


def _unheld(claimed: _Figures, known: _Figures, own: _Figures) -> set[str]:
    """What the answer claims and neither the parts (`known`) nor, where they leave room for it, the user (`own`) said."""
    def unknown(kind: str) -> set:
        """A date or a time of the user's own may be repeated when the parts name none."""
        return getattr(claimed, kind) - (getattr(known, kind) or getattr(own, kind))

    wrong = claimed.ids - known.ids - own.ids | unknown("days") - set(known.values) | unknown("months")
    wrong |= {f"{time // 60}:{time % 60:02}" for time in unknown("times")}
    if known.years or own.years:       # with no year given, the current one is no invention
        wrong |= unknown("years") - set(known.values)
    counted = {word for values in known.values.values() for value in values for word in value.phrase}
    for number, uses in claimed.values.items():
        for use in uses - {AT_THE_HOUR}:         # that is a time, looked at above
            if not any(_same(use, source, counted, known.said) for source in known.values.get(number, ())) and not any(
                    _same(use, source, counted, known.said) and not _rivalled(number, use, source, known)
                    for source in own.values.get(number, ())):
                wrong.add(number)
    return wrong


def _same(use: _Value, source: _Value, counted: set[str], said: set[str]) -> bool:
    """May the answer say the number like this, when the source says it like that? `counted` are the words that stand
    in the place of a unit somewhere in the parts, `said` all their words."""
    if source.below and not (use.below or use.down) or use.below and not (source.below or source.down):
        return False
    if not use.per <= (source.per or said):
        return False
    if not use.phrase:
        return True
    if source.phrase:
        return _same_unit(use, source)
    if use.measure:                    # the source names no unit
        return source.after is None or source.after == use.after and source.after in COMPARED.values()
    return use.phrase[0] not in counted or source.after is not None and source.after in (use.after, use.phrase[0])


def _same_unit(one: _Value, other: _Value) -> bool:
    """Do both name the same unit, or count the same thing? A listed unit right after the number has to be in the other
    text too. Of other words one is enough: "2 sessions" for "2 normal sessions"."""
    if one.measure and other.measure and one.measure != other.measure:
        return False
    pairs = ((one, other), (other, one))
    listed = [a.measure in b.phrase for a, b in pairs if a.phrase[0] == a.measure]
    return all(listed) if listed else any(a.phrase[0] in b.phrase for a, b in pairs)


def _rivalled(number: str, use: _Value, asked: _Value, known: _Figures) -> bool:
    """Does a part state another value of the kind that the user asked about? A number without a unit may be of any
    kind, so every other one counts; but a year only stands against a year, and "sprint 12" is a name."""
    kind = use if use.phrase else asked
    others = [(other, value) for other, values in known.values.items() if other != number for value in values]
    if kind.phrase:
        return any(value.phrase and _same_unit(kind, value) for _, value in others)
    if YEAR_RE.fullmatch(number):
        return bool(known.years) or any(YEAR_RE.fullmatch(other) and not value.phrase for other, value in others)
    return bool(others) and not (use.label and use.label == asked.label)


def _in_digits(text: str) -> str:
    """"two weeks" in a part may be "2 weeks" in the answer."""
    return NUMBER_WORD_RE.sub(lambda m: NUMBER_WORDS[m.group(0).lower()], text or "")


def _read(text: str, into: _Figures, vocabulary: _Vocabulary) -> None:
    def date(match: re.Match) -> str:
        found = match.groupdict()
        into.days.update(_plain(v) for k, v in found.items() if v and k[0] == "d")
        into.months.update(MONTHS[(int(v) - 1) % 12] for k, v in found.items() if v and k[0] == "m")
        into.years.update(_plain(v) for k, v in found.items() if v and k[0] == "y")
        return " "

    def time(match: re.Match) -> str:
        hour, minute, half = match.groups()
        into.times.add((int(hour) % 12 + 12 * (half in "pP") if half else int(hour)) * 60 + int(minute or 0))
        if not int(minute or 0):
            into.values.setdefault(_plain(hour), set()).add(AT_THE_HOUR)
        return " "

    def id_(match: re.Match) -> str:
        token = match.group(0)
        if token[0].isalpha() and any(ch.isdecimal() for ch in token) and token.lower() not in vocabulary.units:
            into.ids.add("".join(ch for ch in token.lower() if ch.isalnum()))
            return " "
        return token

    text, start = WORD_RE.sub(id_, TIME_RE.sub(time, DATE_RE.sub(date, text))), 0
    for end in [*(m.end() for m in CLAUSE_END_RE.finditer(text)), len(text)]:
        _read_clause(text, start, end, into, vocabulary)
        start = end


def _read_clause(text: str, start: int, end: int, into: _Figures, vocabulary: _Vocabulary) -> None:
    """The numbers of one clause, the last one first: in "from 58 to 52 bpm" both have the unit of the last."""
    down = not DOWN_WORDS.isdisjoint(re.findall(r"[^\W\d_]+", text[start:end].lower()))
    right, right_starts = _Value(), end
    for match in reversed(list(NUMBER_RE.finditer(text, start, end))):
        number, before, at = _plain(match.group(0)), text[max(match.start() - LOOK_BACK, 0):match.start()], match.end()
        month = _month(number, before, AFTER_DAY_RE.match(text, at))
        if month:
            (into.years if len(number) == 4 else into.days).add(number)
            into.months.add(month)
            continue
        scale = SCALE_RE.match(text, at)
        if scale:
            number = _plain(format(Decimal(number).scaleb(SCALES[scale.group(0).strip().lower()]), "f"))
            at = scale.end()
        phrase, measure, at = vocabulary.phrase_at(text, at)
        in_front = IN_FRONT_RE.search(before)
        if in_front and not measure:   # a sign is a currency, listed or not; letters only when they are listed
            sign = in_front.group(1)
            currency = vocabulary.units.get(sign.lower()) or ("" if sign.isalpha() else sign)
            if currency:
                phrase, measure, before = (currency,), currency, before[:in_front.start()]
        if not phrase and SHARED_RE.fullmatch(text, at, right_starts):
            phrase, measure = right.phrase, right.measure
        after, last = NEXT_WORD_RE.match(text, at), BEFORE_RE.search(before)
        follows, label = after.group(1).lower() if after else "", last.group(2).lower() if last and not phrase else ""
        right, right_starts = _Value(
            phrase, measure, (COMPARED.get(follows) or stem(follows)) if follows else None, _per(text, at, vocabulary),
            stem(label) if label and label not in vocabulary.joining else None, bool(SIGN_RE.search(before)), down), match.start()
        into.values.setdefault(number, set()).add(right)


def _per(text: str, at: int, vocabulary: _Vocabulary) -> frozenset[str]:
    """What a number is counted by: "a month", "/kg", "per square metre a month"."""
    found: set[str] = set()
    while (by := PER_RE.match(text, at)) and (word := vocabulary.word_at(text, by.end())):
        name, listed, at = word
        if by["article"] and not listed:                 # "58 bpm a good sign" counts by nothing
            break
        found.add(name)
    return frozenset(found)


def _month(number: str, before: str, after: Optional[re.Match]) -> Optional[str]:
    """The month that this number is the day or the year of, if it is one. In "on 14 January, 26 servers" the month has its
    day already."""
    last = BEFORE_RE.search(before)
    near = [after.group(1)] if after else []
    near += [last.group(2)] if last and (not last.group(1) or len(number) == 4) else []
    return next((MONTH_NAMES[word.lower()] for word in near if _is_month(word)), None)


def _is_month(word: str) -> bool:
    low = word.lower()
    return low in MONTH_NAMES and (word[0].isupper() or low not in ALSO_A_WORD)


def _plain(number: str) -> str:
    """One spelling for one number: 1,250 and 1250.0 are the same."""
    digits = "".join(str(unicodedata.decimal(ch)) if ch.isdecimal() else ch for ch in number).replace(",", "")
    whole, _, fraction = digits.partition(".")
    fraction = fraction.rstrip("0")
    whole = whole.lstrip("0") or "0"
    return f"{whole}.{fraction}" if fraction else whole
