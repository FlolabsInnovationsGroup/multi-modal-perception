"""Small, deterministic text helpers shared by all of FloOrch's rules.

No model and no network: these are the rule-only parts (the plan's fallback, "enough", exact
phrases for the keyword search) that must keep working when the model service is off.
Word lists and numbers come from settings and are passed in.
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass
from itertools import dropwhile, islice
from typing import Iterable, Iterator, Optional, Sequence

# A word, in any alphabet. Codes and ids stay whole: INV-2031, 4471-B, eeg.reports.v1, q017.
WORD_RE = re.compile(r"[^\W_]+(?:[-_./][^\W_]+)*")
# "what's", "don't", "I'd": what follows the apostrophe is grammar, not a word.
CONTRACTION_RE = re.compile(r"(?<=[^\W_])(?:n['\u2019]t|['\u2019](?:s|d|ll|re|ve|m))\b", re.IGNORECASE)
QUOTED_RE = re.compile(r"[\"\u201c]([^\"\u201c\u201d]{2,})[\"\u201d]")
# Where a sentence may end: after ? ! ; or at a line break, always; at a full stop with a space after it, unless
# `_goes_on` says otherwise. (The doubled plus signs keep it from trying again: a pasted text can hold anything.)
SENTENCE_END_RE = re.compile(r"(?<=[?!;\u061f\uff1f])\s*+(?=[^\s?!;.\u061f\uff1f])|\n\s*+|(?<!\.)\.++(?P<stop>\s++)(?=\S)")
NEXT_WORD_RE = re.compile(r"[^\W_]+")
WORD_CHARS = 40                   # as much is looked at on either side of a full stop
# The number of a list: "2." at the start of a line or of a sentence, "2)" anywhere between two words.
LIST_ITEM_RE = re.compile(r"(?:^[ \t]*+|(?<=[.?!;:])[ \t]++)(?P<a>\d{1,2})\.\s+(?=\S)|(?:^|(?<=\s))\(?(?P<b>\d{1,2})\)\s+(?=\S)",
                          re.MULTILINE)
# A full stop after one of these belongs to the word. After the first kind it never ends a sentence ("Dr. Hale").
# After the second it may ("no. 7" and "etc. and more", but "no. where is it").
NEVER_THE_END = frozenset({"dr", "mr", "mrs", "ms", "prof", "mt", "vs", "e.g", "i.e", "cf", "approx", "ca"})
SELDOM_THE_END = frozenset({"no", "nr", "p", "pp", "fig", "vol", "ext", "max", "min", "etc", "st", "co", "inc", "ltd", "dept", "est", "incl",
                            "excl", "a.m", "p.m", "jan", "feb", "mar", "apr", "jun", "jul", "aug", "sep", "sept", "oct", "nov", "dec"})
QUESTION_MARKS = ("?", "\u061f", "\uff1f")      # also the Arabic and the full-width one
# "I'd like to know ...", "we need a summary": a wish that asks for something. Not "I need it for tomorrow".
WISH_RE = re.compile(r"^(?:i|we)\b.{0,12}?\b(?:want|need|like|wonder|looking)\b(?!\s+(?:it|this|that|them)\b)", re.IGNORECASE)
JOINERS = frozenset({"and", "also", "then", "but", "plus", "so", "or", "please", "ok", "okay", "first", "firstly", "second",
                     "secondly", "next", "finally", "lastly", "btw", "oh", "ah", "hey", "hi", "hello", "well", "anyway",
                     "actually", "ps", "um", "uh", "yes", "yeah"})
# What a message may open with before it comes to the point: "ok and A-23?", "cool, can he train today",
# "thank you so much, and tomorrow?", "never mind, when is the camp".
OPENING_RE = re.compile(
    r"(?:(?:" + "|".join(sorted(JOINERS - {"and", "also", "then", "but", "plus", "so", "or"} | {
        "hm", "hmm", "yep", "yup", "no", "nope", "cool", "great", "nice", "good", "fine", "right", "alright", "perfect", "super", "wow",
        "awesome", "sorry", "wait", "nvm", "never mind", "forget (?:it|that)"}))
    + r"|(?:thanks|thank you|thx|ty|cheers)(?: a lot| so much| very much)?) )+")
OPENING_WORDS = 12                # it is looked for among the first words
JOIN_SPLIT_RE = re.compile(r",?\s+(?:and also|and then|as well as|and|plus|also)\s+", re.IGNORECASE)
AUXILIARIES = frozenset({"is", "are", "was", "were", "am", "do", "does", "did", "can", "could", "should", "would", "will", "shall",
                         "may", "might", "must", "has", "have", "had"})
# What a sentence that only tells something opens with: "I need it for tomorrow", "my knee hurts".
SUBJECTS = frozenset({"i", "we", "you", "he", "she", "it", "they", "my", "our", "your", "his", "her", "its", "their", "this",
                      "that", "these", "those", "there"})
# Where one request may end and the next begin: a comma, "&", a bracket, a dash or a slash with space around it,
# "and" and its kin, or nothing at all in front of "when is", "what does".
BOUNDARY_RE = re.compile(
    r"\s*[&()]\s*|,\s+|\s+[-\u2013\u2014/|]\s+|\s+(?=(?:and|also|plus|then|but|or)\s)|"
    r"\s+(?=(?:what|who|when|where|why|how|which)\s+(?:" + "|".join(sorted(AUXILIARIES)) + r")\b)", re.IGNORECASE)
QUESTION_WORDS = frozenset({"what", "who", "whom", "whose", "when", "where", "why", "how", "which"})
# "Ask Omar when is the camp": what follows one of these is not a question of its own.
ASKING_WORDS = frozenset({"ask", "tell", "check", "know", "show", "explain", "find", "see", "remind", "say", "wonder"})
# Words that ask without saying for what: "can you help me", "how do I ask".
REQUEST_WORDS = ASKING_WORDS | {"help", "look", "let", "give", "get", "make", "do", "please"}
LEADING_JOINERS_RE = re.compile(r"^(?:(?:and|or|but|plus|also|then|so)\b[\s,]*)+", re.IGNORECASE)
TRAILING_JOINERS = frozenset({"and", "or", "but", "plus", "also", "then", "so", "if"})
TRAILING_SIGNS = " ,;&/|-"
WHEN_RE = re.compile(r"\bwhen(?:['\u2019]?s|\s+(?:" + "|".join(sorted(AUXILIARIES)) + r"))\b", re.IGNORECASE)
WHEN_S_RE = re.compile(r"^(?:when|where)['\u2019]?s\b", re.IGNORECASE)      # "when's the camp"
NO_BRACKETS = str.maketrans("()", "  ")
FORM_WORDS = frozenset({"", "in", "with", "as", "using", "like", "only", "briefly", "shortly", "quickly", "me"})
# "And last week?" names a time and no topic.
TIME_WORDS = frozenset({"last", "next", "previous", "time", "today", "yesterday", "tomorrow", "tonight", "morning", "evening", "week",
                        "weeks", "month", "months", "quarter", "year", "years", "day", "days", "monday", "tuesday", "wednesday",
                        "thursday", "friday", "saturday", "sunday", "january", "february", "march", "april", "june", "july",
                        "august", "september", "october", "november", "december"})
MAX_CLAUSES = 24                  # as many are looked at by meaning; a pasted list can have thousands
MAX_PARTS = 12                    # a message with more keeps the rest together in its last part: joined, never dropped
MIN_PART_CONTENT_WORDS = 2


# "5pm", "10km", "58bpm", "3rd": a number with its unit, not an id.
AMOUNT_RE = re.compile(r"\d+(?:[.,]\d+)?(?:am|pm|h|hr|hrs|min|mins|s|sec|ms|km|m|cm|mm|kg|g|mg|ml|l|k|x|bpm|st|nd|rd|th|eur|usd)",
                       re.IGNORECASE)


def words(text: str) -> list[str]:
    """Lower-cased words. An id or a code stays whole (inv-2031); any other joined word is
    split at its joins (heart-rate -> heart, rate)."""
    out: list[str] = []
    for token in WORD_RE.findall(CONTRACTION_RE.sub("", text or "")):
        token = token.lower()
        if is_code(token):
            out.append(token)
        else:
            out.extend(piece for piece in re.split(r"[-_./]", token) if piece)
    return out


def is_code(token: str) -> bool:
    """An id or a code: it holds a digit, and is not a plain small number or a year-like count."""
    if not any(ch.isdigit() for ch in token) or AMOUNT_RE.fullmatch(token):
        return False
    if token.isdigit():
        return len(token) >= 5            # 4471 is a number; 20261223 is an id
    return len(token) >= 3


def stem(word: str) -> str:
    """A light stem, enough to match plurals and verb endings (leave, leaves, leaving -> leav).
    Codes are left alone."""
    w = word.lower()
    if is_code(w) or len(w) <= 3:
        return w
    if w.endswith("ies") and len(w) > 4:
        w = w[:-3] + "y"
    elif w.endswith(("sses", "xes", "zes", "ches", "shes")):
        w = w[:-2]
    elif w.endswith("ing") and len(w) > 5:
        w = w[:-3]
    elif w.endswith("ed") and len(w) > 4:
        w = w[:-2]
    elif w.endswith("s") and not w.endswith(("ss", "us", "is")):
        w = w[:-1]
    if len(w) > 3 and w[-1] == w[-2] and w[-1] not in "aeiouls":    # planned -> plann -> plan
        w = w[:-1]
    if len(w) > 4 and w.endswith("e"):                              # leave, decide -> leav, decid
        w = w[:-1]
    return w


def content_stems(text: str, stopwords: Iterable[str]) -> list[str]:
    """Stems of the words that carry meaning, in order, repeats kept."""
    stop = set(stopwords)
    return [stem(w) for w in words(text) if w not in stop]


def exact_phrases(text: str) -> list[str]:
    """Quoted text, ids and codes, in the order they appear: these go to the keyword search as
    exact phrases (guide p10)."""
    found: list[str] = []
    for match in QUOTED_RE.finditer(text or ""):
        found.append(match.group(1).strip())
    quoted_spans = [m.span() for m in QUOTED_RE.finditer(text or "")]
    for match in WORD_RE.finditer(text or ""):
        if any(a <= match.start() < b for a, b in quoted_spans):
            continue
        if is_code(match.group(0)):
            found.append(match.group(0))
    seen: set[str] = set()
    return [p for p in found if p and not (p.lower() in seen or seen.add(p.lower()))]


def keyword_query(text: str, stopwords: Iterable[str]) -> str:
    """The text as the keyword search takes it (web-search syntax): ids, codes and quoted text as
    exact phrases, then the content words, joined by "or".

    Web-search syntax requires every plain word, so a question typed in full would match almost
    nothing. With "or" the ranking puts the rows that match most first, which is what keeps the
    keyword search useful on its own when the model service is down. Only extracted words and
    phrases go in, so an operator the user happens to type (a minus sign, "or") has no effect."""
    phrases = exact_phrases(text)
    stop = set(stopwords)
    in_phrases = {w for p in phrases for w in words(p)}
    every = list(dict.fromkeys(w for w in words(text) if w not in in_phrases and w != "or"))
    kept = [w for w in every if w not in stop] or ([] if phrases else every)
    return " or ".join([f'"{p}"' for p in phrases] + kept)


def _to_the_point(said: list[str]) -> list[str]:
    """The words of a message without what it only opens with: "ok", "cool", "never mind", "thank you". All of
    them when there is nothing else."""
    opening = OPENING_RE.match(" ".join(said[:OPENING_WORDS]) + " ")
    return said[len(opening.group().split()):] or said if opening else said


def _opening(part: str) -> str:
    """The first word that says what a piece of text does, past "ok", "and", "also", "please"."""
    return next(_saying(_to_the_point(words(part))), "")


def asks(sentence: str, cues: Iterable[str]) -> bool:
    """Does this sentence ask for something? It ends in a question mark, opens with a word that starts
    a request ("what", "tell", "also how"), or states a wish. Otherwise it is background."""
    text = sentence.strip()
    return text.endswith(QUESTION_MARKS) or _opening(text) in set(cues) or bool(WISH_RE.match(text))


def asks_when(text: str) -> bool:
    """Does it ask for a date or a time: "when is the camp", "btw when do we start"?"""
    return bool(WHEN_RE.search(text))


def _saying(said: Iterable[str]) -> Iterator[str]:
    """The words, past "and", "also", "btw" and the number of a list."""
    return (w for w in said if w not in JOINERS and not (w.isdigit() and len(w) <= 2))


def _said(clause: str) -> list[str]:
    """The same for a piece of text; [""] when nothing is left."""
    return list(_saying(words(clause))) or [""]


@dataclass
class _Piece:
    """A stretch of a sentence, with what it says added up, so that joining two of them reads nothing twice: a
    pasted text can have thousands."""
    start: int
    end: int
    first: str                         # its first two words, past "and" and its kin
    second: str
    point: str                         # its first word past "ok", "cool" and the like
    content: int                       # words that carry meaning
    own: int                           # ... and are neither an id nor a time
    beyond: int                        # ... and do more than ask ("help", "show")
    somebody: bool                     # it asks or tells somebody: what follows may be what they are asked
    linked: bool                       # it holds a word like "and"

    def take(self, other: "_Piece") -> None:
        if not self.first:
            self.first, self.second = other.first, other.second
        self.second, self.point, self.end = self.second or other.first, self.point or other.point, other.end
        self.content, self.own, self.beyond = self.content + other.content, self.own + other.own, self.beyond + other.beyond
        self.somebody = self.somebody or other.somebody

    @property
    def is_question(self) -> bool:
        """Put as a question and not as an order: "is he", "when does he", "who pays"."""
        return self.first in AUXILIARIES | QUESTION_WORDS

    @property
    def is_full(self) -> bool:
        """It says something of its own: more than an id and a time."""
        return self.own >= MIN_PART_CONTENT_WORDS

    def stands(self, cues: set[str]) -> bool:
        """It can stand alone: two words that carry meaning, or one after a word that asks ("who is Omar")."""
        return self.content >= MIN_PART_CONTENT_WORDS or self.point in cues and self.beyond > 0


def _pieces(text: str, cuts: Iterable[re.Match], stop: set[str]) -> list[_Piece]:
    """The text between the cuts."""
    found, start = [], 0
    for cut in [*cuts, None]:
        end = cut.start() if cut else len(text)
        said = words(text[start:end])
        content = [w for w in said if w not in stop]
        found.append(_Piece(
            start, end, *[*islice(_saying(said), 2), "", ""][:2], next(_saying(_to_the_point(said)), ""), len(content),
            sum(not is_code(w) and w not in TIME_WORDS for w in content), sum(w not in REQUEST_WORDS for w in content),
            not ASKING_WORDS.isdisjoint(said), not JOINERS.isdisjoint(said)))
        start = cut.end() if cut else end
    return found


def _is_request(piece: _Piece, sentence: str, cues: set[str], before: Optional[_Piece] = None) -> bool:
    """Is this piece a request of its own? `before` is what stands in front of it, None at the start of a
    sentence. Inside a sentence some clauses only look like one: "when he has recovered", "which is due on
    Monday", "who is on call" after a name, and "is tired" after its subject."""
    first, second = piece.first, piece.second
    if first in ("when", "where"):
        opening = LEADING_JOINERS_RE.sub("", sentence[piece.start:min(piece.end, piece.start + WORD_CHARS)].strip())
        return second in AUXILIARIES or bool(WHEN_S_RE.match(opening))
    if before is not None and first in ("which", "who") and second in AUXILIARIES:
        return first == "who" and before.is_question
    if before is not None and first in AUXILIARIES and not before.is_question:
        return second in SUBJECTS or is_code(second)
    return first in cues


def _cut_at_requests(sentence: str, cues: set[str], stop: set[str]) -> list[str]:
    """The sentence, cut wherever one whole request ends and another begins."""
    first, *rest = _pieces(sentence, BOUNDARY_RE.finditer(sentence), stop)
    found, last, linked = [first], first.end, False
    for piece in rest:
        before = found[-1]
        between = linked or piece.linked or bool(sentence[last:piece.start].strip())       # a sign, or a word like "and"
        last, linked = piece.end, not piece.first and between                               # nothing but "and": it links the next one
        embedded = not between and before.somebody                                          # "ask Omar when is the camp"
        if (not embedded and (between or before.is_question) and _is_request(before, sentence, cues) and before.stands(cues)
                and _is_request(piece, sentence, cues, before) and piece.stands(cues)):
            found.append(piece)
        else:
            before.take(piece)
    return [sentence] if len(found) == 1 else [_tidy(sentence[p.start:p.end]) for p in found]


def _cut_at_joins(clause: str, stop: set[str]) -> list[str]:
    """The clause, cut at "and" where both sides can stand alone. A side that cannot stays with the one before
    it: "the score of A-17 and A-09 from last week" is one thing asked of two people."""
    first, *rest = _pieces(clause, JOIN_SPLIT_RE.finditer(clause), stop)
    found = [first]
    for piece in rest:
        if found[-1].is_full and piece.is_full:
            found.append(piece)
        else:
            found[-1].take(piece)
    return [clause[p.start:p.end] for p in found]


def _goes_on(word: str, before: str, after: str) -> bool:
    """Does the sentence go on after this word and its full stop? After an abbreviation ("Dr. Hale", "no. 7"),
    an initial ("J. Novak") and the number of a list ("2. when is the camp"). `before` is what the sentence says
    up to that word."""
    low, following = word.lower().strip("(\"'"), NEXT_WORD_RE.match(after)
    then = following.group(0) if following else ""
    asks_next = then.lower() in QUESTION_WORDS | AUXILIARIES
    if low.isdigit():
        return len(low) <= 2 and (not before.strip() or then[:1].isdigit())          # "2. when is the camp", "1. 2. 2027"
    if low in NEVER_THE_END:
        return True
    if low in SELDOM_THE_END:
        return then[:1].isdigit() or then[:1].islower() and not asks_next
    return len(low) == 1 and low.isalpha() and then[:1].isupper() and not asks_next


def _list_items(text: str) -> list[str]:
    """The items of a numbered list, also when it is typed in one line: "1) the budget 2) the camp". The text
    itself when it is none, as in "1. 2. 2027"."""
    marks: list[re.Match] = []
    for mark in LIST_ITEM_RE.finditer(text):
        if int(mark.group("a") or mark.group("b")) == len(marks) + 1:
            marks.append(mark)
    items = [text[m.end():end] for m, end in zip(marks, [*(m.start() for m in marks[1:]), len(text)])]
    if len(items) < 2 or not all(WORD_RE.search(item) for item in items):
        return [text]
    return [text[:marks[0].start()], *items]


def sentences(text: str) -> list[str]:
    """The sentences of a message, whatever case they are typed in: people in a chat do not always use capitals,
    and a sentence may end in an id ("... the score of A-17. who takes the dog")."""
    return [sentence for item in _list_items(text or "") for sentence in _sentences(item)]


def _sentences(text: str) -> list[str]:
    found, start = [], 0
    for end in SENTENCE_END_RE.finditer(text):
        if end.group("stop"):
            said = text[max(start, end.start() - WORD_CHARS):end.start()]
            word = (said.split() or [""])[-1]
            if _goes_on(word, said[:len(said) - len(word)], text[end.end():end.end() + WORD_CHARS]):
                continue
        found.append(text[start:end.end()])
        start = end.end()
    return [s for s in (" ".join(raw.split()) for raw in [*found, text[start:]]) if s]


def _tidy(clause: str) -> str:
    """A clause cut out of a sentence, without the words and signs that joined it to the others."""
    clause = LEADING_JOINERS_RE.sub("", " ".join(clause.translate(NO_BRACKETS).split()))
    return re.sub(r" (?=[?!.,;])", "", clause[:_end_of(clause)])


def _end_of(clause: str) -> int:
    """Where a clause ends without the signs and joining words after it: "the budget, and" -> "the budget"."""
    end = len(clause.rstrip(TRAILING_SIGNS))
    while True:
        start = end
        while start and clause[start - 1].isalpha():
            start -= 1
        if clause[start:end].lower() not in TRAILING_JOINERS or not start or clause[start - 1] not in TRAILING_SIGNS:
            return end
        while start and clause[start - 1] in TRAILING_SIGNS:
            start -= 1
        end = start


def split_parts(question: str, stopwords: Iterable[str] = (), cues: Iterable[str] = ()) -> list[str]:
    """The parts of a question with several parts. One part: [question].

    A sentence is cut wherever one request ends and the next begins ("has he recovered, when is the camp,
    and who is on call?"), and at "and" also where both sides say something of their own. With `cues`, a sentence
    that asks for nothing ("I need it for tomorrow.") is background, as long as another one does ask;
    `loose_ends` names the ones that may ask after all.

    Nothing that asks is ever dropped. A piece that cannot stand alone ("Why?") stays with the one before
    it, and what is over MAX_PARTS stays together in the last part."""
    text = " ".join((question or "").split())
    if not text:
        return []
    stop, cues, found = set(stopwords), set(cues), sentences(question)
    if cues:
        found = [s for s in found if asks(s, cues)] or found
    parts: list[tuple[_Piece, list[str]]] = []
    for sentence in found:
        for clause in _cut_at_requests(sentence, cues, stop) if cues else [sentence]:
            for piece in filter(None, (p.strip(" ,") for p in _cut_at_joins(clause, stop))):
                said = _pieces(piece, (), stop)[0]
                if parts and not (parts[-1][0].stands(cues) and said.stands(cues)):
                    parts[-1][0].take(said)
                    parts[-1][1].append(piece)
                else:
                    parts.append((said, [piece]))
    if len(parts) <= 1:
        return [" ".join(parts[0][1])] if parts and cues else [text]
    made = [" ".join(pieces) for _, pieces in parts]
    return made if len(made) <= MAX_PARTS else [*made[:MAX_PARTS - 1], "; ".join(made[MAX_PARTS - 1:])]


def clauses(part: str, stopwords: Iterable[str]) -> list[str]:
    """The part, cut at every place where a clause may end; a piece that says nothing stays with the one
    before it, and so does everything after MAX_CLAUSES. For whoever can tell by meaning which of them is a
    request for somebody else."""
    part, stop, spans, start = " ".join(part.split()), set(stopwords), [], 0
    for cut in [*islice(BOUNDARY_RE.finditer(part), MAX_CLAUSES - 1), None]:
        end = cut.start() if cut else len(part)
        if spans and not any(w not in stop for w in words(part[start:end])):
            spans[-1] = (spans[-1][0], end)
        else:
            spans.append((start, end))
        start = cut.end() if cut else end
    pieces = [piece for piece in (_tidy(part[a:b]) for a, b in spans) if piece]
    return pieces if len(pieces) > 1 else []


def loose_ends(question: str, stopwords: Iterable[str], cues: Iterable[str]) -> list[str]:
    """The sentences that do not plainly ask, next to one that does: "And the leave policy.", "I also forgot
    when the camp is.", "Training starts on Monday." Some are one more wish and some are background, and a
    rule cannot always tell them apart; `only_tells` names the ones that look like background."""
    stop, cues, found = set(stopwords), set(cues), sentences(question)
    asking = [asks(s, cues) for s in found]
    if not any(asking):
        return []                                # then every sentence is a part already
    return [s for s, asked in zip(found, asking) if not asked and any(w not in stop for w in words(s))]


def says_nothing_new(sentence: str, stopwords: Iterable[str]) -> bool:
    """"Interesting.", "ok, understood", "nice work": hardly a word of its own, and nothing that asks."""
    stop, said = set(stopwords), _to_the_point(words(sentence))
    return QUESTION_WORDS.isdisjoint(said) and sum(w not in stop for w in said) < MIN_PART_CONTENT_WORDS and not any(map(is_code, said))


def only_tells(sentence: str) -> bool:
    """It looks like background: it opens with who or what it is about, or its verb comes later ("my knee
    hurts", "the bus was late", "thanks, that helps"), and no question is folded into it ("I forgot when the camp is")."""
    said = list(_saying(_to_the_point(words(sentence)))) or [""]
    return QUESTION_WORDS.isdisjoint(said) and (said[0] in SUBJECTS or any(w in AUXILIARIES for w in said[1:]))


def about_the_answer(part: str, wishes: Iterable[str]) -> bool:
    """"... and keep it short", "reply in German": a wish about the form of the answer, not one more question.
    "Reply to Omar" and "answer his mail" are things to do."""
    first, second = (*_said(part), "")[:2]
    return first in set(wishes) and (first not in ("reply", "answer", "respond") or second in FORM_WORDS)


def asked_parts(question: str, stopwords: Iterable[str], cues: Iterable[str], wishes: Iterable[str]) -> list[str]:
    """The parts of a question that need something found for them."""
    parts = split_parts(question, stopwords, cues)
    return [p for p in parts if not about_the_answer(p, wishes)] or parts


def is_small_talk(message: str, phrases: Iterable[str], stopwords: Iterable[str]) -> bool:
    """"Thanks!", "ok, good night": only words that ask for nothing and name nothing. "How much is it?" and
    "hello, who am I" hold no other words either, but they ask, so they are none."""
    said, talk = words(message), set(phrases)
    known = talk | set(stopwords)
    if not said or talk.isdisjoint(said) or not known.issuperset(said):
        return False
    if any(mark in message for mark in QUESTION_MARKS) or not QUESTION_WORDS.isdisjoint(said):
        return False
    rest = list(dropwhile(lambda w: w in talk or w in JOINERS, said))
    return not rest or rest[0] not in REQUEST_WORDS and not (rest[0] in AUXILIARIES and rest[1:2] and rest[1] in SUBJECTS)


def start_and_end(text: str, max_chars: int) -> str:
    """A long text cut to its start and its end, where the question usually is. Short text as it is."""
    if len(text) <= max_chars:
        return text
    half = max(max_chars // 2, 1)
    return f"{text[:half].rsplit(None, 1)[0]} ... {text[-half:].split(None, 1)[-1]}"


def overlap(part: str, text: str, stopwords: Iterable[str]) -> float:
    """Share of the part's distinct content stems that the text holds: 0..1."""
    wanted = set(content_stems(part, stopwords))
    if not wanted:
        return 0.0
    have = set(content_stems(text, stopwords))
    return len(wanted & have) / len(wanted)


def is_short_lookup(question: str, max_words: int) -> bool:
    """An id, a code, or a handful of words: one query, no rewrite (guide p9)."""
    return 0 < len(words(question)) <= max_words


def points_back(question: str, back_words: Iterable[str]) -> bool:
    """A follow-up that means little on its own: "and in March?", "ok and in May?", "what about A-09?", "is that one
    still open?". It is short, but it is not a lookup: what it is about was said in an earlier turn."""
    said, back = _to_the_point(words(question)), set(back_words)
    return bool(said) and (said[0] in ("and", "or", "but", "so") or said[1:2] == ["about"] and said[0] in ("what", "how")
                           or any(w in back for w in said))


def says_little(question: str, back_words: Iterable[str], stopwords: Iterable[str], own: int = 1) -> bool:
    """A follow-up that cannot be placed without the turn before it: it points back and, ids, codes and
    times aside, holds at most `own` words that carry meaning (0: "and for A-09?", "and last week?", 1: "is
    that high?"). "Why?" holds nothing at all, so it is one too."""
    said, empty = _to_the_point(words(question)), set(stopwords) | set(back_words) | TIME_WORDS
    codes = [w for w in said if is_code(w)]
    count = sum(w not in empty for w in said) - len(codes)
    return count <= own and points_back(question, back_words) or bool(said) and count == 0 and not codes


def refers_to_past(question: str, cues: Sequence[str]) -> bool:
    """Does the question point back at the conversation? Decides needs_history by rule."""
    text = " " + " ".join(words(question)) + " "
    return any(f" {cue} " in text for cue in cues)


def cosine(a: Sequence[float], b: Sequence[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    return dot / (na * nb) if na and nb else 0.0
