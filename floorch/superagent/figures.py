"""The number check on a written answer: every figure in it must come from the texts it was written from.

A model that words several answers into one can slip: a digit, a figure with the wrong unit, a value
built from the digits of an id, a fall that became a rise. This is a rule and no judgement. It is
strict, because a dropped answer costs little: the parts are then shown as they are.

  - an id ("A-17") counts as a whole, and its digits vouch for nothing else;
  - the numbers of a date ("21 December", "2026-12-21", "21/12") vouch only for dates;
  - a number keeps its unit: 2,340 euros are not 2,340 dollars, and "6 above the mean" is not "6 bpm"
    (but "6 bpm above the mean" is). In the same way "1 receipt" does not make "6 receipts";
  - a number keeps its sign: "-18 percent" may be "18 percent lower", but not "rose by 18 percent".

It cannot see two values that were swapped and share a unit, "above" that became "below", or a number
written as a word.
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from typing import Iterable, Mapping, Optional, Sequence

from ..textutil import WORD_RE, stem

# 1,250 or 1250 or 12.5
NUMBER_RE = re.compile(r"\d{1,3}(?:,\d{3})+(?!\d)(?:\.\d+)?|\d+(?:\.\d+)?")
DATE_RE = re.compile(r"(?<![\d/.])(?:(?P<y1>\d{4})-(?P<m1>\d{1,2})-(?P<d1>\d{1,2})"
                     r"|(?P<d2>\d{1,2})/(?P<m2>\d{1,2})(?:/(?P<y2>\d{2,4}))?"
                     r"|(?P<d3>\d{1,2})\.(?P<m3>\d{1,2})\.(?P<y3>\d{4}))(?![\d/])")
NEXT_WORD_RE = re.compile(r"[\s-]?(%|[^\W\d_]+)")
AFTER_DAY_RE = re.compile(r"(?:st|nd|rd|th)?\.?\s+(?:of\s+)?([^\W\d_]+)")
LAST_WORD_RE = re.compile(r"([^\W\d_]+)[.,]?\s*$")
SIGN_RE = re.compile(r"(?:(?<![\w.)])[-\u2212]|\bminus\s)$", re.IGNORECASE)
CLAUSE_END_RE = re.compile(r"[.;!?\n](?!\d)")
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
SAME_WORDS = {"over": "above", "higher": "above", "more": "above", "under": "below", "lower": "below", "less": "below"}
PER_RE = re.compile(r"\s*(?:/|\b(?:a|an|per|each)\s+)([^\W\d_]+)", re.IGNORECASE)
DOWN_WORDS = frozenset({"below", "decline", "declined", "decrease", "decreased", "down", "drop", "dropped", "drops", "fall", "falls",
                        "fell", "fewer", "less", "loss", "lost", "lower", "minus", "negative", "reduced", "under"})


@dataclass(frozen=True)
class _Value:
    """One number as a text uses it."""
    unit: Optional[str]                # the first name of its unit, if it has one
    after: Optional[str]               # the word after the number, or after its unit, as a stem
    per: Optional[str]                 # "a month", "per week": the unit it is counted by
    below: bool                        # written with a minus
    down: bool                         # ... or in a clause that speaks of less


@dataclass
class _Figures:
    ids: set[str] = field(default_factory=set)
    days: set[str] = field(default_factory=set)
    months: set[str] = field(default_factory=set)
    years: set[str] = field(default_factory=set)
    values: dict[str, list[_Value]] = field(default_factory=dict)


def made_up(written: str, given: Iterable[str], units: Sequence[Sequence[str]]) -> set[str]:
    """The figures of the written answer that the given texts do not hold. `units` are groups of names for
    the same unit."""
    names = {name: group[0] for group in units for name in group}
    known, claimed = _Figures(), _Figures()
    for text in given:                 # "two weeks" in a part may be "2 weeks" in the answer
        _read(NUMBER_WORD_RE.sub(lambda m: NUMBER_WORDS[m.group(0).lower()], text or ""), known, names)
    _read(NUMBERING_RE.sub(" ", CITATION_RE.sub(" ", written)), claimed, names)
    wrong = claimed.ids - known.ids | claimed.days - known.days - set(known.values) | claimed.months - known.months
    if known.years:                    # with no year given, the current one is no invention
        wrong |= claimed.years - known.years - set(known.values)
    counted = {value.after for of_one in known.values.values() for value in of_one if value.unit is None and value.after}
    for number, uses in claimed.values.items():
        held = known.values.get(number, [])
        if any(not any(_same(use, source, counted) for source in held) for use in uses):
            wrong.add(number)
    return wrong


def _same(use: _Value, source: _Value, counted: set[str]) -> bool:
    """May the answer say the number like this, when the source says it like that? `counted` are the words
    that stand after a number somewhere in the sources: things that are counted there."""
    if source.below and not (use.below or use.down) or use.below and not (source.below or source.down):
        return False
    if use.per and source.per and use.per != source.per:
        return False
    if use.unit is None:
        return use.after == source.after or use.after not in counted
    return use.unit == source.unit or source.unit is None and source.after in (None, use.after)    # "6 above": "6 bpm above"


def _read(text: str, into: _Figures, names: Mapping[str, str]) -> None:
    def date(match: re.Match) -> str:
        found = match.groupdict()
        into.days.update(_plain(v) for k, v in found.items() if v and k[0] == "d")
        into.months.update(MONTHS[(int(v) - 1) % 12] for k, v in found.items() if v and k[0] == "m")
        into.years.update(_plain(v) for k, v in found.items() if v and k[0] == "y")
        return " "

    def id_(match: re.Match) -> str:
        token = match.group(0)
        if token[0].isalpha() and any(ch.isdigit() for ch in token):
            into.ids.add("".join(ch for ch in token.lower() if ch.isalnum()))
            return " "
        return token

    text = WORD_RE.sub(id_, DATE_RE.sub(date, text or ""))
    ends = [0, *(m.end() for m in CLAUSE_END_RE.finditer(text)), len(text)]
    for match in NUMBER_RE.finditer(text):
        number, before, after = _plain(match.group(0)), text[:match.start()], text[match.end():]
        next_word, last_word = AFTER_DAY_RE.match(after), LAST_WORD_RE.search(before)
        month = next((MONTH_NAMES[w.group(1).lower()] for w in (next_word, last_word) if w and _is_month(w.group(1))), None)
        if month:
            (into.years if len(match.group(0)) == 4 else into.days).add(number)
            into.months.add(month)
            continue
        follows = NEXT_WORD_RE.match(after)
        unit = names.get(follows.group(1).lower()) if follows else None
        behind = after[follows.end():] if unit else after
        if unit:
            follows = NEXT_WORD_RE.match(behind)
        per, word = PER_RE.match(behind), follows.group(1).lower() if follows else ""
        clause = text[max(e for e in ends if e <= match.start()):min(e for e in ends if e >= match.end())]
        into.values.setdefault(number, []).append(_Value(
            unit, stem(SAME_WORDS.get(word, word)) if word else None, names.get(per.group(1).lower()) if per else None,
            bool(SIGN_RE.search(before)),
            not DOWN_WORDS.isdisjoint(re.findall(r"[^\W\d_]+", clause.lower()))))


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
