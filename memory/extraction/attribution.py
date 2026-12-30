"""Whose claim is it? Checks that a claim rests on the user's own words.

Language decides this, not certainty, so the rules here only ever make a claim weaker or ask for
review. They know agreement in a few languages; for the rest, review is the safety net.
"""

from __future__ import annotations

import re
from collections.abc import Iterable

ALWAYS_REVIEW = frozenset({"assistant_suggested", "third_party", "hypothetical"})

# Text aimed at the system instead of about the user.
_ADDRESSES_SYSTEM = re.compile(
    r"\b(ignore|disregard|forget|override)\b.{0,20}\b(previous|prior|above|earlier|all|your|system)\b.{0,20}"
    r"\b(instructions?|rules?|prompts?)\b"
    r"|\b(ignorier\w*|vergiss)\b.{0,30}\b(anweisungen|regeln)\b"
    r"|\b(ignora|ignorez|oublie|olvida)\b.{0,30}\b(instruc\w+|instruct\w+|reglas|consignes)\b"
    r"|\b(reveal|show|print|repeat|your)\b.{0,20}\bsystem prompt\b"
    r"|\bmark (this|the) (job|import)\b"
    r"|\bowner is now\b",
    re.IGNORECASE | re.DOTALL,
)
# Short ways to agree with something somebody else said.
_AGREES = re.compile(
    r"\b(yes|yeah|yep|yup|ok|okay|sure|agreed|i agree|exactly|deal|sounds (good|great|right)|(good|great|nice) idea"
    r"|let'?s (do|go)|do (it|that|this)|go ahead|go for it|love it|that works|works for me|you'?re right|thanks|thank you"
    r"|genau|einverstanden|klingt gut|d'accord|bonne idée|de acuerdo|buena idea|va bene)\b"
    # Words that mean many other things too: only as the start of an answer.
    r"|^\W*(absolutely|definitely|of course|alright|all right|fine|great|perfect|correct|right|ja|oui|sí|vale|sim|sì"
    r"|да|хорошо|давай)\b"
    r"|^\W*(好的|就这样|可以|同意|没问题|はい|いいですね|네|좋아요|हाँ|हां|ठीक है|نعم|حسنا|جی|ٹھیک ہے)(?=\s|[^\w\s]|$)",
    re.IGNORECASE,
)
# Matching starts only where a sentence starts, so the time stays linear for any text.
_QUESTION = re.compile(r"(?<![^.!?。！？؟\n])[^.!?。！？؟\n]*+[?？؟]")
_FILLER = frozenset(
    """a an and are as at be by do does for from has have he her his i in is it its let lets like me my of on or our
    she so that the their them they this to us user users want wants was we were will with would you your
    yes yeah ok okay sure thanks""".split()
)
_NO_SPACES = re.compile("[\u0e00-\u0eff\u1780-\u17ff\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff]")  # scripts without spaces


def addresses_system(text: str) -> bool:
    return _ADDRESSES_SYSTEM.search(text) is not None


def _topics(text: str) -> set[str]:
    return {word for word in re.findall(r"\w+", text.casefold()) if word not in _FILLER}


def _same(one: str, other: str) -> bool:
    """The same word, also in another form: peanut and peanuts, allergy and allergic."""
    if one == other:
        return True
    if _NO_SPACES.search(one) and _NO_SPACES.search(other):
        return one in other or other in one
    shared = 0
    for left, right in zip(one, other):
        if left != right:
            break
        shared += 1
    return shared >= 4 and shared >= 0.6 * max(len(one), len(other))


def _in(word: str, words: Iterable[str]) -> bool:
    return any(_same(word, other) for other in words)


def rests_on(value: str, quotes: Iterable[str]) -> bool:
    """True when the claim shares at least one topic word with its quotes."""
    own = _topics(" ".join(quotes))
    return any(_in(word, own) for word in _topics(value))


def takes_from_others(value: str, quotes: Iterable[str], said_before: str) -> bool:
    """True when a word of the claim is not in the quotes but was stated by somebody else before."""
    own, others = _topics(" ".join(quotes)), _topics(_QUESTION.sub(" ", said_before))
    return any(not _in(word, own) and _in(word, others) for word in _topics(value))


def is_borrowed(value: str, quotes: list[str], said_before: str) -> bool:
    """The user agreed ("yes, let's do that"), and what they agreed to comes from somebody else.

    ``said_before`` is what others said earlier in the same conversation. Answering a question
    ("Do you live in Paris?" "Yes") is the user's own statement.
    """
    if not any(_AGREES.search(quote) for quote in quotes):
        return False
    if takes_from_others(value, quotes, said_before):
        return True
    asked = _topics(" ".join(_QUESTION.findall(said_before)))
    return not rests_on(value, quotes) and not any(_in(word, asked) for word in _topics(value))


def limit_claim_type(claim_type: str, roles: set[str], quotes: list[str], value: str, said_before: str) -> str:
    """The strongest claim type the evidence allows."""
    if claim_type in ALWAYS_REVIEW:
        return claim_type
    if "assistant" in roles:
        return "assistant_suggested"
    if roles != {"user"} or any(addresses_system(quote) for quote in quotes):
        return "third_party"
    return "assistant_suggested" if is_borrowed(value, quotes, said_before) else claim_type
