"""Hold back messages with secrets or health details before any text reaches a model.

This is a minimal net, not a classifier. It knows common key formats, the usual English ways to
state a password, payment card numbers and a short list of English health words. It misses secrets
without a known shape, other languages, rare conditions, and anything written to avoid it. Each
message is judged alone: a reply that repeats a password without calling it one is not caught.
It also holds back some harmless messages, because a lost memory costs less than a leaked secret.

A message is held back whole. Masking a part would move positions and falsify quotes. Results
are category codes and counts, never the text that matched.

Every repeat in the patterns has an upper limit, so the time grows in line with the text.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, replace

from memory.extraction.types import NormalizedRecord
from memory.imports.filters import has_user_message

PRIVATE_KEY = "private_key"
API_KEY = "api_key"
PASSWORD = "password"
CARD_NUMBER = "card_number"
HEALTH = "health"
WITHHELD = "withheld"  # why a conversation was left out: nothing from the user remained

_PRIVATE_KEY = re.compile(r"-----BEGIN [A-Z0-9 ]{0,30}PRIVATE KEY|PuTTY-User-Key-File-")

_API_KEY = re.compile(
    r"(?<![A-Za-z0-9])(?:"
    r"sk-(?=[A-Za-z_-]{0,60}[0-9])[\w-]{20}"  # OpenAI, Anthropic; the digit tells it from words-with-hyphens
    r"|[sr]k_(?:live|test)_[A-Za-z0-9]{16}|whsec_[A-Za-z0-9]{20}"  # Stripe
    r"|A(?:KIA|SIA)[0-9A-Z]{16}"  # AWS
    r"|gh[pousr]_[A-Za-z0-9]{30}|github_pat_\w{30}|glpat-[\w-]{20}"
    r"|xox[abeoprs]-[A-Za-z0-9-]{10}|xapp-[A-Za-z0-9-]{10}"  # Slack
    r"|AIza[\w-]{35}|ya29\.[\w-]{20}"  # Google
    r"|hf_[A-Za-z0-9]{30}|npm_[A-Za-z0-9]{30}|SG\.[\w-]{16,40}\.[\w-]{16}"
    r"|eyJ[\w-]{10,500}\.eyJ[\w-]{10}"  # signed web token
    r")",
    re.ASCII,
)
# "api_key = ...", "Bearer ...": no known shape, so the value must be long and hold a digit.
_NAMED_KEY = re.compile(
    r"(?:(?:api|secret|access|private|account)[ _-]?key|token|secret)"
    r"[\"'`*]{0,3}\s{0,20}(?:=|:|\bis\b)[\s\"'`*]{0,5}(?=[^\s0-9]{0,60}[0-9])[\w.+/=~:-]{16}"
    r"|\bbearer\s{1,3}(?=[^\s0-9]{0,60}[0-9])[\w.+/=~-]{20}",
    re.IGNORECASE | re.ASCII,
)

_BOLD_END = r"(?:[*_]{1,3}\s{1,3})?"  # "**Password:** x", as assistants write; the space tells it from "password: **x**"

_PASSWORD = re.compile(
    r"(?<!\b1)(?:passwords?|passwd|pwd|passcode|passphrase)(?![a-z])[\"'`*_]{0,3}"
    r"(?:\s{1,3}(?:for|to|on|of)\s(?:[^\n.,;:!?=]|\.(?=\S)){1,40}?)?"  # "password for the router is ..."
    r"\s{0,20}(?:=|:|\b(?:is|was)\b\s{0,3}:?)\s{0,3}(?:(?:now|still|just|currently)\s{1,3})?"
    + _BOLD_END + r"(?P<quote>[\"'`*\u201c\u2018]{0,3})(?P<value>[^\s\"'`*\u201d\u2019]{1,64})",
    re.IGNORECASE,
)
# "password hunter2", "password's hunter2", "changed my password to hunter2", "pw is hunter2", "| Password | hunter2 |".
# Less clear, so the value must look like a password: see _looks_secret.
_LOOSE_PASSWORD = re.compile(
    r"\b(?:(?:password|passwd|passcode|passphrase|pwd)(?:'s)?(?P<clear>\s{0,3}[:=]\s{0,3}|\s{1,3}(?:to\s{1,3}|->\s{0,3}))"
    r"|(?:passwords?|passwd|passcode|passphrase|pwd|pw|pass)[\"'`*_]{0,3}"
    r"(?:\s{1,3}(?:is|are|as|will\s{1,3}be|should\s{1,3}be|-)\s{1,3}|\s{0,3}\|\s{0,3})"
    r"|(?:password|passwd|passcode|passphrase|pwd)(?:'s)?\s{1,3}"
    r"|(?:pass|pw)(?P<short>\s{0,3}[:=]\s{0,3}))" + _BOLD_END + r"[\"'`*]{0,3}(?P<value>[^\s\"'`*]{5,64})",
    re.IGNORECASE,
)
_PASSWORD_LAST = re.compile(  # "hunter2 is my wifi password"
    r"(?<!\S)[\"'`*(]{0,3}(?P<value>[^\s\"'`*]{5,64})[\"'`*]{0,3}\s{1,3}(?:is|was)\s{1,3}(?:my|the|our|your)\s{1,3}(?:[\w-]{1,12}\s{1,3}){0,2}"
    r"(?:password|passcode|passphrase|pwd|pw)\b(?!\s{1,3}(?:manager|app))",
    re.IGNORECASE,
)
_CODE = re.compile(
    r"\b(?:(?:my|the|your|our|his|her)\s{1,3}pin|(?:alarm|door|gate|entry|access|security|unlock|wi-?fi)\s{1,3}(?:\w{1,12}\s{1,3}){0,2}(?:code|key))\b"
    r"[^\n.,?!]{0,40}?(?:\bis|:|=)\s{0,3}" + _BOLD_END + r"(?=\S{0,30}[0-9])[\w#*-]{3,32}",
    re.IGNORECASE,
)
_RECOVERY = re.compile(r"\b(?:recovery|seed|backup)\s{1,3}phrase\b[^a-z]{0,5}(?:is\b[^a-z]{0,5})?(?:[a-z]{3,8}[\s,]{1,3}){11}[a-z]{3,8}", re.IGNORECASE)
# getpass(), form["password"], which end at the bracket or quote, varchar(255), and names such as self.password.
_PROGRAM_CODE = re.compile(
    r"[A-Za-z_][\w.]{0,60}[(\[][)\]]?|n?(?:var)?char\([0-9]{1,5}|(?:self|this|request|settings|config|event\.target|process\.env|os\.environ)\.[A-Za-z_][\w.]{0,60}"
)
_PIN = re.compile(r"\b(?:pin|pin code|pin number|cvv|cvc)[*_]{0,3}\s{0,3}(?:=|:|\bis\b)[\s*_]{0,6}[0-9]{3,8}\b", re.IGNORECASE)
_URL_LOGIN = re.compile(r"://[^\s:/@]{0,100}:[^\s/@]{1,100}@")
# Words that follow "password is" or "password:" when no password is given.
_NOT_A_PASSWORD = frozenset(
    """
    about accepted already always automatically being better blank broken case case-sensitive changed checked compared
    compromised correct created different easy empty encrypted enough entered expired exposed false forgotten generated good gone hacked hard hashed
    hidden important incorrect invalid known leaked locked long longer lost managed mandatory missing must needed never none
    null okay only optional outdated passed please plain protected public random really rejected required reset safe same
    saved secure sensitive sent short shown simple something stolen stored string strong supposed there true typed unique
    unknown unsafe used user valid visible weak what when where which working written wrong your
    """.split()
)
_MIN_PASSWORD_LENGTH = 4  # shorter words after "password is" are grammar: "in", "not", "too"

_CARD = re.compile(
    # Looked at without consuming it, so that "2027 4111 ..." does not hide the card behind the year.
    r"(?<!\w)(?<![0-9]\.)(?=([0-9]{13,19}"
    r"|[0-9]{4}([ -])[0-9]{4}\2[0-9]{4}\2[0-9]{4}"
    r"|[0-9]{4}([ -])[0-9]{6}\3[0-9]{4,5})(?!\w))",
    re.ASCII,
)
_CARD_START = re.compile(r"[456]|2[2-7]|3[04689]|37|35[0-9]{14}$")  # how payment cards begin

# Only words that are about health in nearly every use. Left out on purpose: patient, cold, virus,
# injection, operation, stroke, symptom, treatment, condition, bipolar, diagnose.
_HEALTH_TERMS = (
    "diagnosed with", "my diagnosis", "blood pressure", "blood sugar", "heart attack", "heart disease",
    "heart failure", "chronic pain", "chronic illness", "panic attacks?", "panic disorder", "eating disorder",
    "bipolar disorder", "self harm", "sleep apnea", "kidney disease", "multiple sclerosis", "allergic to",
    "mental illness", "medical history", "my (?:doctor|psychiatrist|therapist|medication)", "had a stroke",
    "(?<!great )depression", "anxiety", "antidepressants?", "suicidal", "schizophrenia", "adhd", "ptsd", "autism",
    "autistic", "insomnia", "dementia", "alzheimer", "parkinson's", "epilepsy", "epileptic", "migraines?", "cancer",
    "tumou?rs?", "chemotherapy", "biopsy", "dialysis", "diabetes", "diabetic", "insulin", "asthma", "arthritis",
    "hypertension", "hepatitis", "hiv", "herpes", "chlamydia", "endometriosis", "pregnant", "pregnancy",
    "miscarriage", "infertility", "abortion", "anorexia", "bulimia", "surgery", "psychiatrist", "hospitali[sz]ed",
    "prescribed", "lupus", "crohn'?s", "ocd", "celiac", "coeliac", "mastectomy", "high cholesterol", "ivf", "chemo",
    "lithium(?! (?:ion|battery|batteries|polymer|cells?))", "zoloft", "i have bipolar", "i am bipolar", "i'm bipolar", "torn (?:acl|ligament|meniscus)",
    "sertraline", "prozac", "xanax", "metformin",
)
_HEALTH = re.compile(rf"\b(?:{'|'.join(_HEALTH_TERMS)})\b".replace(" ", r"[\s-]"), re.IGNORECASE)

# Typographic forms of the characters the patterns look for: curly quotes, special spaces and hyphens, full width.
_PLAIN = str.maketrans(
    {chr(code + 0xFEE0): chr(code) for code in range(0x21, 0x7F)}
    | dict.fromkeys("\u2018\u2019", "'")
    | dict.fromkeys("\u201c\u201d", '"')
    | dict.fromkeys("\u2010\u2011\u2012\u2013\u2014", "-")
    | dict.fromkeys("\u00a0\u2007\u2009\u202f\u3000", " ")
)


def _is_card(digits: str) -> bool:
    """Starts like a payment card and passes the Luhn checksum, which one ordinary number in ten does."""
    total = 0
    for place, digit in enumerate(reversed(digits)):
        value = int(digit) * (1 + place % 2)
        total += value - 9 if value > 9 else value
    return total % 10 == 0 and _CARD_START.match(digits) is not None


def _states_password(text: str) -> bool:
    for match in _PASSWORD.finditer(text):
        value = match["value"].rstrip(".,;:!?)")
        if value.lower() == "password" and "=" in match[0]:  # program code: login(password=password)
            continue
        if match["quote"] and len(value) >= _MIN_PASSWORD_LENGTH:
            return True
        if len(value) >= _MIN_PASSWORD_LENGTH and value.lower() not in _NOT_A_PASSWORD and not _PROGRAM_CODE.fullmatch(value):
            return True
    for match in _LOOSE_PASSWORD.finditer(text):
        value = match["value"].rstrip(".,;:!?)")
        if _looks_secret(value) or ((match["clear"] or match["short"]) and value.isdecimal()):
            return True
    if any(_looks_secret(match["value"]) for match in _PASSWORD_LAST.finditer(text)):
        return True
    return any(pattern.search(text) for pattern in (_PIN, _CODE, _RECOVERY, _URL_LOGIN))


def _looks_secret(value: str) -> bool:
    """Letters mixed with a digit or a special sign, as passwords are and ordinary words are not."""
    mixed = any(ch.isalpha() for ch in value) and any(not ch.isalpha() and ch not in "-'/." for ch in value)
    return len(value) >= 5 and mixed and not _PROGRAM_CODE.fullmatch(value)


def find_sensitive(text: str) -> tuple[str, ...]:
    """The category codes found in the text, each at most once."""
    text = text.translate(_PLAIN)
    found = {
        PRIVATE_KEY: _PRIVATE_KEY.search(text) is not None,
        API_KEY: _API_KEY.search(text) is not None or _NAMED_KEY.search(text) is not None,
        PASSWORD: _states_password(text),
        CARD_NUMBER: any(_is_card(re.sub(r"[^0-9]", "", match[1])) for match in _CARD.finditer(text)),
        HEALTH: _HEALTH.search(text) is not None,
    }
    return tuple(category for category, hit in found.items() if hit)


def must_stay(text: str, *, health_consent: bool) -> list[str]:
    """Why this text must not go to a model; empty when it may. Nothing allows a secret."""
    return [code for code in find_sensitive(text) if not (code == HEALTH and health_consent)]


@dataclass(frozen=True)
class Screened:
    records: tuple[NormalizedRecord, ...]
    conversations_skipped: dict[str, int]  # by reason
    messages_withheld: int
    withheld_by_category: dict[str, int]  # a message with two categories counts in both


def screen(records: Sequence[NormalizedRecord], *, health_consent: bool = False, need_user: bool = True) -> Screened:
    """The records without the messages that must not leave.

    ``health_consent`` is the user's own yes to sending health details. Nothing allows a secret.
    A conversation is skipped when no message of the user remains, or with ``need_user`` off (pasted
    text, where the speaker may be unknown) when nothing remains.
    """
    kept, withheld = [], 0
    conversations: Counter[str] = Counter()
    categories: Counter[str] = Counter()
    for record in records:
        remaining = []
        for message in record.messages:
            found = must_stay(message.text, health_consent=health_consent)
            if found:
                withheld += 1
                categories.update(found)
            else:
                remaining.append(message)
        if has_user_message(remaining) if need_user else remaining:
            kept.append(replace(record, messages=tuple(remaining)))
        else:
            conversations[WITHHELD] += 1
    return Screened(tuple(kept), dict(conversations), withheld, dict(categories))
