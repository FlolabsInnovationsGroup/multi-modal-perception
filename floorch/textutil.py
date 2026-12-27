"""Small, deterministic text helpers shared by all of FloOrch's rules.

No model and no network: these are the rule-only parts (the plan's fallback, "enough", exact
phrases for the keyword search) that must keep working when the model service is off.
Word lists and numbers come from settings and are passed in.
"""
from __future__ import annotations

import math
import re
from typing import Callable, Iterable, Optional, Sequence

# A word, in any alphabet. Codes and ids stay whole: INV-2031, 4471-B, eeg.reports.v1, q017.
WORD_RE = re.compile(r"[^\W_]+(?:[-_./][^\W_]+)*")
# "what's", "don't", "I'd": what follows the apostrophe is grammar, not a word.
CONTRACTION_RE = re.compile(r"(?<=[^\W_])(?:n['\u2019]t|['\u2019](?:s|d|ll|re|ve|m))\b", re.IGNORECASE)
QUOTED_RE = re.compile(r"[\"\u201c]([^\"\u201c\u201d]{2,})[\"\u201d]")
# A sentence ends at ? ! ; or a line break, or at a full stop after a word of three letters or more (not
# after "Dr." or in "v1.2") when a capital letter follows.
SENTENCE_SPLIT_RE = re.compile(r"(?<=[?!;\u061f\uff1f])\s*(?=\S)|(?<=[^\W_]{3}\.)\s+(?=[^\W\d_a-z])|\n+")
QUESTION_MARKS = ("?", "\u061f", "\uff1f")      # also the Arabic and the full-width one
# "I'd like to know ...", "we need a summary": a wish that asks for something. Not "I need it for tomorrow".
WISH_RE = re.compile(r"^(?:i|we)\b.{0,12}?\b(?:want|need|like|wonder|looking)\b(?!\s+(?:it|this|that|them)\b)", re.IGNORECASE)
JOINERS = frozenset({"and", "also", "then", "but", "plus", "so", "or", "please", "ok", "okay", "first", "firstly", "second",
                     "secondly", "next", "finally", "lastly", "btw", "oh", "ah", "hey", "hi", "hello", "well", "anyway",
                     "actually", "ps", "um", "uh", "yes", "yeah"})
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
TRAILING_JOINERS_RE = re.compile(r"(?:[\s,;&/|-]+(?:and|or|but|plus|also|then|so|if)\b)*[\s,;&/|-]*$", re.IGNORECASE)
WHEN_RE = re.compile(r"\bwhen(?:['\u2019]?s|\s+(?:" + "|".join(sorted(AUXILIARIES)) + r"))\b", re.IGNORECASE)
WHEN_S_RE = re.compile(r"^(?:when|where)['\u2019]?s\b", re.IGNORECASE)      # "when's the camp"
NO_BRACKETS = str.maketrans("()", "  ")
FORM_WORDS = frozenset({"", "in", "with", "as", "using", "like", "only", "briefly", "shortly", "quickly", "me"})
# "And last week?" names a time and no topic.
TIME_WORDS = frozenset({"last", "next", "previous", "time", "today", "yesterday", "tomorrow", "tonight", "morning", "evening", "week",
                        "weeks", "month", "months", "quarter", "year", "years", "day", "days", "monday", "tuesday", "wednesday",
                        "thursday", "friday", "saturday", "sunday", "january", "february", "march", "april", "june", "july",
                        "august", "september", "october", "november", "december"})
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


def _opening(part: str) -> str:
    """The first word that says what a piece of text does, past "and", "also", "please"."""
    return _said(part)[0]


def asks(sentence: str, cues: Iterable[str]) -> bool:
    """Does this sentence ask for something? It ends in a question mark, opens with a word that starts
    a request ("what", "tell", "also how"), or states a wish. Otherwise it is background."""
    text = sentence.strip()
    return text.endswith(QUESTION_MARKS) or _opening(text) in set(cues) or bool(WISH_RE.match(text))


def asks_when(text: str) -> bool:
    """Does it ask for a date or a time: "when is the camp", "btw when do we start"?"""
    return bool(WHEN_RE.search(text))


def _said(clause: str) -> list[str]:
    """The words of a clause, past "and", "also", "btw" and the number of a list."""
    return [w for w in words(clause) if w not in JOINERS and not (w.isdigit() and len(w) <= 2)] or [""]


def _is_question(clause: str) -> bool:
    """Put as a question and not as an order: "is he", "when does he", "who pays"."""
    return _said(clause)[0] in AUXILIARIES | QUESTION_WORDS


def _is_request(clause: str, cues: set[str], before: Optional[str] = None) -> bool:
    """Is this clause a request of its own? `before` is the clause in front of it, None at the start of a
    sentence. Inside a sentence some clauses only look like one: "when he has recovered", "which is due on
    Monday", "who is on call" after a name, and "is tired" after its subject."""
    first, second = (*_said(clause), "")[:2]
    if first in ("when", "where"):
        return second in AUXILIARIES or bool(WHEN_S_RE.match(LEADING_JOINERS_RE.sub("", clause.strip())))
    if before is not None and first in ("which", "who") and second in AUXILIARIES:
        return first == "who" and _is_question(before)
    if before is not None and first in AUXILIARIES and not _is_question(before):
        return second in SUBJECTS or is_code(second)
    return first in cues


def _cut_at_requests(sentence: str, cues: set[str], stands: Callable[[str], bool]) -> list[str]:
    """The sentence, cut wherever one whole request ends and another begins."""
    spans, start = [], 0
    for cut in BOUNDARY_RE.finditer(sentence):
        spans.append((start, cut.start()))
        start = cut.end()
    spans.append((start, len(sentence)))
    found = [spans[0]]
    for (_, last_end), (begin, end) in zip(spans, spans[1:]):
        before, piece = sentence[found[-1][0]:found[-1][1]], sentence[begin:end]
        between = sentence[last_end:begin].strip() or _said(piece) != words(piece)      # a sign, or a word like "and"
        embedded = not between and not set(words(before)).isdisjoint(ASKING_WORDS)       # "ask Omar when is the camp"
        if (not embedded and (between or _is_question(before)) and _is_request(before, cues) and stands(before)
                and _is_request(piece, cues, before) and stands(piece)):
            found.append((begin, end))
        else:
            found[-1] = (found[-1][0], end)
    return [sentence] if len(found) == 1 else [_tidy(sentence[a:b]) for a, b in found]


def _tidy(clause: str) -> str:
    """A clause cut out of a sentence, without the words and signs that joined it to the others."""
    clause = " ".join(clause.translate(NO_BRACKETS).split())
    return re.sub(r"\s+(?=[?!.,;])", "", TRAILING_JOINERS_RE.sub("", LEADING_JOINERS_RE.sub("", clause)))


def split_parts(question: str, stopwords: Iterable[str] = (), cues: Iterable[str] = ()) -> list[str]:
    """The parts of a question with several parts. One part: [question].

    A sentence is cut wherever one request ends and the next begins ("has he recovered, when is the camp,
    and who is on call?"), and at "and" also when every clause holds two words that carry meaning. With
    `cues`, a sentence that asks for nothing ("I need it for tomorrow.") is background, as long as another
    one does ask; `loose_ends` names the ones that may ask after all.

    Nothing that asks is ever dropped. A piece that cannot stand alone ("Why?") stays with the one before
    it, and what is over MAX_PARTS stays together in the last part."""
    text = " ".join((question or "").split())
    if not text:
        return []
    stop, cues = set(stopwords), set(cues)

    def content(piece: str) -> list[str]:
        return [w for w in words(piece) if w not in stop]

    def full(piece: str) -> bool:
        return len(content(piece)) >= MIN_PART_CONTENT_WORDS

    def stands(piece: str) -> bool:
        """Full, or one word that carries meaning after a word that asks ("who is Omar")."""
        return full(piece) or _opening(piece) in cues and any(w not in REQUEST_WORDS for w in content(piece))

    sentences = [s for s in (" ".join(raw.split()) for raw in SENTENCE_SPLIT_RE.split(question.strip())) if s]
    if cues:
        sentences = [s for s in sentences if asks(s, cues)] or sentences
    pieces: list[str] = []
    for sentence in sentences:
        for clause in _cut_at_requests(sentence, cues, stands) if cues else [sentence]:
            joined = [c for c in JOIN_SPLIT_RE.split(clause) if c.strip()]
            pieces += joined if all(full(c) for c in joined) else [clause]
    parts: list[str] = []
    for piece in (p.strip(" ,") for p in pieces):
        if parts and not (stands(parts[-1]) and stands(piece)):
            parts[-1] = f"{parts[-1]} {piece}"
        elif piece:
            parts.append(piece)
    if len(parts) <= 1:
        return parts if parts and cues else [text]
    return parts if len(parts) <= MAX_PARTS else [*parts[:MAX_PARTS - 1], "; ".join(parts[MAX_PARTS - 1:])]


def clauses(part: str, stopwords: Iterable[str]) -> list[str]:
    """The part, cut at every place where a clause may end; a piece that says nothing stays with the one
    before it. For whoever can tell by meaning which of them is a request for somebody else."""
    stop, spans, start = set(stopwords), [], 0
    for cut in [*BOUNDARY_RE.finditer(part), None]:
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
    stop, cues = set(stopwords), set(cues)
    sentences = [s for s in (" ".join(raw.split()) for raw in SENTENCE_SPLIT_RE.split((question or "").strip())) if s]
    if not any(asks(s, cues) for s in sentences):
        return []                                # then every sentence is a part already
    return [s for s in sentences if not asks(s, cues) and any(w not in stop for w in words(s))]


def only_tells(sentence: str) -> bool:
    """It looks like background: it opens with who or what it is about, or its verb comes later ("my knee
    hurts", "the bus was late"), and no question is folded into it ("I forgot when the camp is")."""
    said = _said(sentence)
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
    """"Thanks!", "ok, good night": only words that ask for nothing and name nothing."""
    said, talk = words(message), set(phrases)
    return bool(said) and any(w in talk for w in said) and all(w in talk or w in set(stopwords) for w in said)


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
    """A follow-up that means little on its own: "and in March?", "what about A-09?", "is that one still
    open?". It is short, but it is not a lookup: what it is about was said in an earlier turn."""
    said, back = words(question), set(back_words)
    return bool(said) and (said[0] in ("and", "or", "but", "so") or said[1:2] == ["about"] and said[0] in ("what", "how")
                           or any(w in back for w in said))


def says_little(question: str, back_words: Iterable[str], stopwords: Iterable[str], own: int = 1) -> bool:
    """A follow-up that cannot be placed without the turn before it: it points back and, ids, codes and
    times aside, holds at most `own` words that carry meaning (0: "and for A-09?", "and last week?", 1: "is
    that high?"). "Why?" holds nothing at all, so it is one too."""
    said, empty = words(question), set(stopwords) | set(back_words) | TIME_WORDS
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
