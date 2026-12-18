"""code_generation.helpers: the small functions everyday and office users ask for (tiers 1-2).

Tier 1 (everyday): average a list ignoring blanks, tidy a typed name, split a bill fairly.
Tier 2 (office):   clean a CSV row, add business days to a date, mask an e-mail address, make a URL slug.

Each helper has random parameters (what counts as blank, which weekend, which null markers...), a reference
model, a reference solution written separately, and a list of plausible mistakes (the `0` that `if v:`
drops, banker's rounding, float() accepting "1e3", counting the start day...). The hidden tests are edge
inputs, random inputs, and inputs that expose each mistake (see g_codegen_util.assemble).
"""
from __future__ import annotations

import datetime as dt
import random
import re
from typing import Any, Optional

from flobench.gen import Draft, register
from flobench.gen.g_codegen_util import Domain, Mutant, assemble, compile_entry, py_block, show_value

# Every difficulty knob, keyed by level.
#   twist_p            chance of each optional twist (extra null markers, Fri/Sat weekend, hyphen rule...)
#   boundary_per_rule  how many rounds of hand-aimed edge inputs
#   n_random           random inputs
#   kill_tries         search budget per plausible mistake for an input that exposes it
#   edge_p             share of edge items
LEVELS: dict[int, dict[str, Any]] = {
    1: dict(twist_p=0.3, boundary_per_rule=1, n_random=6, kill_tries=150, edge_p=0.4, max_tokens=2000),
    2: dict(twist_p=0.6, boundary_per_rule=1, n_random=8, kill_tries=250, edge_p=0.4, max_tokens=2500),
}

ASK = "Put the function in one python code block. Use only the Python standard library."


class Helper(Domain):
    rules: list = []
    MUTS: tuple[tuple[str, str], ...] = ()
    intro = ""

    def mutants(self):
        out = []
        for kind, label in self.MUTS:
            src = self.source(gmut=kind)
            out.append(Mutant(kind, label, src, fn=compile_entry(src, self.entry)))
        return out


# =================================================================== tier 1: everyday

class Average(Helper):
    entry = "average"
    supports = ("trivial_or_empty", "noisy_input")
    MUTS = (("detail", "`if not v` also drops the value 0"), ("empty", "wrong result for no values"),
            ("noisy", "whitespace-only strings not treated as blank"))

    def __init__(self, rng, level, kn, edge_kind):
        self.empty = rng.choice((None, 0.0))
        self.what = rng.choice(("daily step counts", "test scores", "weekly spending", "sleep hours", "run times"))

    def signature(self):
        return "average(values)"

    def spec(self):
        empty = "None" if self.empty is None else "0.0"
        return "\n".join([
            f"I copy my {self.what} from a spreadsheet and some cells are empty. Can you write a Python function "
            f"`average(values)` that gives me the average?",
            "",
            "- `values` is a list. Each item is an int, a float, None, or a string.",
            "- Blank items are ignored: None, and strings that are empty or contain only whitespace.",
            "- Any other string holds a number, possibly with spaces around it (like \" 4.5 \"); use its value "
            "`float(s)`.",
            "- The number 0 is a real value, not a blank.",
            f"- Return the mean of the remaining values as a float. If no values remain, return {empty}.",
        ])

    def run(self, args):
        (values,) = args
        nums = []
        for v in values:
            if isinstance(v, str):
                if v.strip() == "":
                    continue
                nums.append(float(v))
            elif v is not None:
                nums.append(v)
        if not nums:
            return self.empty
        total = 0
        for x in nums:
            total = total + x
        return total / len(nums)

    def source(self, order=None, muts=None, gmut=None):
        blank = "not v.strip()" if gmut != "noisy" else 'v == ""'
        skip_none = "if not v:" if gmut == "detail" else "if v is None:"
        empty = repr(self.empty) if gmut != "empty" else ("0" if self.empty is None else "None")
        return "\n".join([
            "def average(values):", "    nums = []", "    for v in values:", f"        {skip_none}",
            "            continue", "        if isinstance(v, str):", f"            if {blank}:", "                continue",
            "            v = float(v)", "        nums.append(v)", "    if not nums:", f"        return {empty}",
            "    return sum(nums) / len(nums)"]) + "\n"

    def _item(self, rng):
        r = rng.random()
        if r < 0.12:
            return None
        if r < 0.22:
            return rng.choice(("", " ", "  ", "\t"))
        if r < 0.32:
            return rng.choice((0, 0.0, "0"))
        if r < 0.5:
            return f"{rng.choice(('', ' '))}{rng.randint(0, 500) / rng.choice((1, 2, 4))}{rng.choice(('', ' '))}"
        if r < 0.75:
            return rng.randint(-5, 900)
        return rng.randint(0, 4000) / 8

    def random_args(self, rng):
        return ([self._item(rng) for _ in range(rng.randint(1, 8))],)

    def boundary_args(self, rng, per_rule):
        return [([],), ([None, "", "  "],), ([0, 0, 4],), ([" 7 ", None, 3],), (["\t", 0.0, "2.5"],), ([5],)]


class TidyName(Helper):
    entry = "tidy_name"
    supports = ("noisy_input", "trivial_or_empty")
    MUTS = (("noisy", "only strips the ends, keeps repeated inner spaces"),
            ("case", "does not lowercase the rest of each word"),
            ("detail", "uses str.title()"),
            ("empty", "blank input not handled"))

    def __init__(self, rng, level, kn, edge_kind):
        self.hyphen = rng.random() < 0.5 + kn["twist_p"] / 2

    def signature(self):
        return "tidy_name(name)"

    def spec(self):
        hy = ('Hyphenated parts count as separate words for this: "anna-lena" becomes "Anna-Lena".' if self.hyphen
              else 'A hyphen does NOT start a new word: "anna-lena" becomes "Anna-lena".')
        return "\n".join([
            "People type their names into my sign-up form in all sorts of ways. Write a Python function "
            "`tidy_name(name)` that cleans a name up:",
            "",
            "- Remove spaces, tabs and newlines at the start and end, and replace every run of whitespace inside "
            "the name with a single space.",
            "- In every word, make the first character uppercase and all the other characters lowercase.",
            f"- {hy}",
            "- If the name is empty or only whitespace, return an empty string \"\".",
        ])

    def _word(self, w, case=False):
        def cap(p):
            return p[:1].upper() + (p[1:] if case else p[1:].lower())
        return "-".join(cap(p) for p in w.split("-")) if self.hyphen else cap(w)

    def run(self, args):
        (name,) = args
        return " ".join(self._word(w) for w in name.split())

    def source(self, order=None, muts=None, gmut=None):
        rest = "p[1:]" if gmut == "case" else "p[1:].lower()"
        cap = (["def _cap(p):", f"    return p[:1].upper() + {rest}", ""])
        if self.hyphen:
            word = '"-".join(_cap(p) for p in w.split("-"))'
        else:
            word = "_cap(w)"
        if gmut == "detail":
            body = ["def tidy_name(name):", "    return \" \".join(name.split()).title()"]
            return "\n".join(body) + "\n"
        split = 'name.strip().split(" ")' if gmut == "noisy" else "name.split()"
        body = ["def tidy_name(name):"]
        if gmut == "empty":
            body += ["    words = name.split()", "    if not words:", "        return None"]
        body += [f"    return \" \".join({word} for w in {split})"]
        return "\n".join(cap + body) + "\n"

    PARTS = ("anna", "LENA", "mcDonald", "jean", "luc", "MARIA", "garcia", "lopez", "van", "der", "berg",
             "ahmed", "khan", "li", "x", "smith", "jones", "eLIF", "nguyen")

    def random_args(self, rng):
        words = []
        for _ in range(rng.randint(1, 4)):
            w = rng.choice(self.PARTS)
            if rng.random() < 0.3:
                w += "-" + rng.choice(self.PARTS)
            if rng.random() < 0.3:
                w = w.swapcase()
            words.append(w)
        seps = [rng.choice((" ", " ", "  ", "\t", " \n ")) for _ in words]
        return (rng.choice(("", " ", "  ")) + "".join(w + s for w, s in zip(words, seps)).rstrip(" ")
                + rng.choice(("", " ", "\n")),)

    def boundary_args(self, rng, per_rule):
        return [("",), ("   ",), ("  aNNa   lena-MARIA  ",), ("jean-luc\tPICARD",), ("x",)]


class SplitBill(Helper):
    entry = "split_bill"
    supports = ("trivial_or_empty", "numeric_precision")
    MUTS = (("rounding", "tip rounded with round() (halves to even)"),
            ("detail", "leftover cents given to the wrong people"),
            ("empty", "no guard for zero people"))

    def __init__(self, rng, level, kn, edge_kind):
        self.first = rng.random() < 0.5

    def signature(self):
        return "split_bill(total_cents, people, tip_percent)"

    def spec(self):
        who = "the first" if self.first else "the last"
        return "\n".join([
            "We split restaurant bills in a group chat and I want a little Python function for it: "
            "`split_bill(total_cents, people, tip_percent)`.",
            "",
            "- `total_cents` is the bill in cents (an int >= 0), `people` is an int, `tip_percent` is an int "
            "(like 15).",
            "- The tip is tip_percent percent of the bill, rounded to the nearest cent, with exact halves rounded "
            "up (e.g. 12.5 cents becomes 13).",
            "- Everyone pays the same whole number of cents of (bill + tip), rounded down; the cents left over are "
            f"handed out one each to {who} people in the list, so the shares add up exactly to bill + tip.",
            "- Return the list of shares, one int per person, in order.",
            "- If `people` is 0 or less, return an empty list.",
        ])

    def run(self, args):
        total, people, tip = args
        if people <= 0:
            return []
        t = total * tip
        tip_c = t // 100 + (1 if t % 100 >= 50 else 0)
        grand = total + tip_c
        base, extra = divmod(grand, people)
        shares = [base] * people
        idx = range(extra) if self.first else range(people - extra, people)
        for i in idx:
            shares[i] += 1
        return shares

    def source(self, order=None, muts=None, gmut=None):
        tip = "round(total_cents * tip_percent / 100)" if gmut == "rounding" else "(total_cents * tip_percent + 50) // 100"
        first = self.first != (gmut == "detail")
        give = ("[base + 1 if i < extra else base for i in range(people)]" if first
                else "[base + 1 if i >= people - extra else base for i in range(people)]")
        lines = ["def split_bill(total_cents, people, tip_percent):"]
        if gmut != "empty":
            lines += ["    if people <= 0:", "        return []"]
        lines += [f"    tip = {tip}", "    grand = total_cents + tip", "    base, extra = divmod(grand, people)",
                  f"    return {give}"]
        return "\n".join(lines) + "\n"

    def random_args(self, rng):
        tip = rng.choice((0, 10, 12, 15, 18, 20, 25))
        total = rng.randint(100, 30000)
        if rng.random() < 0.4 and tip:  # a bill whose tip is an exact half cent (when one exists)
            for _ in range(100):
                if (total * tip) % 100 == 50:
                    break
                total += 1
        return (total, rng.randint(1, 7), tip)

    def boundary_args(self, rng, per_rule):
        return [(0, 3, 15), (1000, 0, 10), (999, 1, 0), (1010, 4, 15), (2530, 3, 10), (5, 6, 20)]


# =================================================================== tier 2: office

NULLS = ("n/a", "na", "-", "null", "none", "?")


class CleanRow(Helper):
    entry = "clean_row"
    supports = ("noisy_input",)
    MUTS = (("case", "null markers compared case-sensitively"),
            ("noisy", "fields not stripped before they are classified"),
            ("detail", "try int() / float() instead of the stated patterns"))

    def __init__(self, rng, level, kn, edge_kind):
        self.sep = rng.choice((",", ";", "|", "\t"))
        self.nulls = sorted(rng.sample(NULLS, rng.randint(2, 4)))
        self.bools = rng.random() < kn["twist_p"]

    def signature(self):
        return "clean_row(line)"

    def spec(self):
        sep = {"\t": "a tab character", ",": "a comma", ";": "a semicolon", "|": "a vertical bar `|`"}[self.sep]
        nulls = ", ".join(f'"{n}"' for n in self.nulls)
        lines = [
            "Our supplier sends exports where every line looks a bit different. Write a Python function "
            "`clean_row(line)` that turns one line into a list of clean values.",
            "",
            f"- Fields are separated by {sep} (no quoting or escaping; split on every separator). "
            "An empty `line` is one empty field.",
            "- Strip spaces and tabs from both ends of each field, then turn it into a value using the first rule "
            "that matches:",
            f"  1. Empty, or equal to one of {nulls} ignoring upper/lower case: None.",
        ]
        n = 2
        if self.bools:
            lines.append(f'  {n}. "yes" or "no" ignoring case: True or False.')
            n += 1
        lines += [
            f"  {n}. Matches the regular expression `-?[0-9]+` exactly: that int (leading zeros allowed, \"007\" is 7).",
            f"  {n + 1}. Matches `-?[0-9]+\\.[0-9]+` exactly: that float.",
            f"  {n + 2}. Anything else (including \"1e3\", \".5\", \"5.\" and \"+3\"): the stripped string.",
            "- Return the list of values in order.",
        ]
        return "\n".join(lines)

    def _value(self, f, gmut=None):
        g = f if gmut == "noisy" else f.strip(" \t")
        if g.strip(" \t") == "" or (g.lower() if gmut != "case" else g) in self.nulls:
            return None
        if self.bools and g.lower() in ("yes", "no"):
            return g.lower() == "yes"
        if re.fullmatch(r"-?[0-9]+", g):
            return int(g)
        if re.fullmatch(r"-?[0-9]+\.[0-9]+", g):
            return float(g)
        return g.strip(" \t")

    def run(self, args):
        (line,) = args
        return [self._value(f) for f in line.split(self.sep)]

    def source(self, order=None, muts=None, gmut=None):
        nulls = tuple(self.nulls)
        lines = ["import re", "", "def clean_row(line):", "    out = []", f"    for field in line.split({self.sep!r}):"]
        lines.append("        f = field" if gmut == "noisy" else '        f = field.strip(" \\t")')
        low = "f" if gmut == "case" else "f.lower()"
        lines += [f'        if f.strip(" \\t") == "" or {low} in {nulls!r}:', "            out.append(None)"]
        if self.bools:
            lines += ['        elif f.lower() in ("yes", "no"):', '            out.append(f.lower() == "yes")']
        if gmut == "detail":
            lines += ["        else:", "            try:", "                out.append(int(f))", "            except ValueError:",
                      "                try:", "                    out.append(float(f))", "                except ValueError:",
                      '                    out.append(f.strip(" \\t"))']
        else:
            lines += ['        elif re.fullmatch(r"-?[0-9]+", f):', "            out.append(int(f))",
                      '        elif re.fullmatch(r"-?[0-9]+\\.[0-9]+", f):', "            out.append(float(f))",
                      "        else:", '            out.append(f.strip(" \\t"))']
        lines.append("    return out")
        return "\n".join(lines) + "\n"

    FIELDS = ("Acme Ltd", "42", "-7", "007", "3.50", "-0.25", "1e3", ".5", "5.", "+3", "yes", "No", "YES",
              "", "London", "SKU-114", "12 kg", "N/A", "n/a", "NULL", "Null", "-", "?", "none", "None", "na", "NA",
              "1,5", "2024-03-01", "x")

    def _field(self, rng):
        f = rng.choice(self.FIELDS)
        if f == "1,5" and self.sep == ",":
            f = "1.5.0"
        pad = rng.random()
        if pad < 0.25:
            f = " " + f
        elif pad < 0.4:
            f = f + "  "
        elif pad < 0.5:
            f = "\t" + f + " "
        return f

    def random_args(self, rng):
        return (self.sep.join(self._field(rng) for _ in range(rng.randint(1, 7))),)

    def boundary_args(self, rng, per_rule):
        s = self.sep
        n = self.nulls[0]
        return [("",), (s,), (f" {n.upper()} {s}{n}{s} - {s}-5{s}5.0 ",), (f"1e3{s}.5{s}5.{s}+3{s}007",),
                (f"\tYes {s} no{s}maybe",)]


WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")


class BusinessDays(Helper):
    entry = "add_business_days"
    supports = ("boundary", "trivial_or_empty")
    MUTS = (("obo", "counts the start date itself as the first business day"),
            ("detail", "holidays never match (compares date objects with strings)"),
            ("empty", "moves a start date that is not a business day forward first"))

    def __init__(self, rng, level, kn, edge_kind):
        self.weekend = (5, 6) if rng.random() > kn["twist_p"] / 2 else (4, 5)

    def signature(self):
        return "add_business_days(start, n, holidays)"

    def spec(self):
        we = " and ".join(WEEKDAYS[d] for d in self.weekend)
        return "\n".join([
            "For our invoicing sheet I need a Python function `add_business_days(start, n, holidays)` that finds a "
            "due date.",
            "",
            '- `start` is a date string "YYYY-MM-DD", `n` is an int >= 0, and `holidays` is a list of "YYYY-MM-DD" '
            "strings.",
            f"- Business days are all days except {we} and the holidays.",
            "- Starting from `start`, step forward one calendar day at a time and count each business day you land "
            "on (the start date itself is never counted). Return the date on which the count reaches n, as "
            '"YYYY-MM-DD".',
            "- If n is 0, return `start` unchanged (even if it is not a business day).",
        ])

    def run(self, args):
        start, n, holidays = args
        d = dt.date.fromisoformat(start)
        hol = {dt.date.fromisoformat(h) for h in holidays}
        count = 0
        while count < n:
            d = d + dt.timedelta(days=1)
            if d.weekday() not in self.weekend and d not in hol:
                count += 1
        return d.isoformat()

    def source(self, order=None, muts=None, gmut=None):
        hol = "set(holidays)" if gmut == "detail" else "{date.fromisoformat(h) for h in holidays}"
        lines = ["from datetime import date, timedelta", "", "def add_business_days(start, n, holidays):",
                 "    d = date.fromisoformat(start)", f"    hol = {hol}", f"    weekend = {self.weekend!r}"]
        if gmut == "empty":
            lines += ["    while d.weekday() in weekend or d in hol:", "        d += timedelta(days=1)"]
        if gmut == "obo":
            lines += ["    count = 1 if d.weekday() not in weekend and d not in hol else 0"]
        else:
            lines += ["    count = 0"]
        lines += ["    while count < n:", "        d += timedelta(days=1)",
                  "        if d.weekday() not in weekend and d not in hol:", "            count += 1",
                  "    return d.isoformat()"]
        return "\n".join(lines) + "\n"

    def random_args(self, rng):
        start = dt.date(rng.choice((2023, 2024, 2025, 2026)), rng.randint(1, 12), rng.randint(1, 28))
        if rng.random() < 0.3:
            start = dt.date(start.year, 12, rng.randint(24, 31))
        hol = sorted({(start + dt.timedelta(days=rng.randint(0, 20))).isoformat() for _ in range(rng.randint(0, 3))})
        return (start.isoformat(), rng.choice((0, 1, 1, 2, 3, 5, 10, rng.randint(1, 40))), hol)

    def boundary_args(self, rng, per_rule):
        sat = dt.date(2024, 2, 24)  # a Saturday
        return [(sat.isoformat(), 0, []), ("2024-02-28", 1, ["2024-02-29"]), ("2024-12-31", 1, ["2025-01-01"]),
                ((sat - dt.timedelta(days=1)).isoformat(), 1, []), ("2025-02-27", 3, [])]


class MaskEmail(Helper):
    entry = "mask_email"
    supports = ("boundary", "trivial_or_empty")
    MUTS = (("obo", "short local parts (2 characters) masked with the long rule"),
            ("case", "domain not lowercased"), ("detail", "splits at the first @ instead of the last"),
            ("empty", "no None for addresses without a usable @"))

    def __init__(self, rng, level, kn, edge_kind):
        self.star = rng.choice(("*", "*", "#", "x"))

    def signature(self):
        return "mask_email(address)"

    def spec(self):
        s = self.star
        return "\n".join([
            "Before we share a customer list with a partner we hide most of each e-mail address. Write a Python "
            "function `mask_email(address)`:",
            "",
            "- Strip whitespace from both ends of `address`. Split it at the LAST \"@\" into a local part and a "
            "domain.",
            "- If there is no \"@\", or the local part or the domain is empty, return None.",
            f'- If the local part has 1 or 2 characters, keep its first character and replace the rest with "{s}" '
            f'("ab" becomes "a{s}").',
            f'- Otherwise keep its first and last characters and replace each character in between with "{s}" '
            f'("maria" becomes "m{s * 3}a").',
            "- Return the masked local part + \"@\" + the domain in lowercase.",
        ])

    def run(self, args):
        a = args[0].strip()
        i = a.rfind("@")
        if i <= 0 or i == len(a) - 1:
            return None
        local, dom = a[:i], a[i + 1:]
        if len(local) <= 2:
            m = local[0] + self.star * (len(local) - 1)
        else:
            m = local[0] + self.star * (len(local) - 2) + local[-1]
        return m + "@" + dom.lower()

    def source(self, order=None, muts=None, gmut=None):
        split = 'address.partition("@")' if gmut == "detail" else 'address.rpartition("@")'
        cmp = "<" if gmut == "obo" else "<="
        dom = "domain" if gmut == "case" else "domain.lower()"
        lines = ["def mask_email(address):", "    address = address.strip()", f"    local, at, domain = {split}"]
        if gmut != "empty":
            lines += ["    if not at or not local or not domain:", "        return None"]
        lines += [f"    if len(local) {cmp} 2:", f"        masked = local[0] + {self.star!r} * (len(local) - 1)",
                  "    else:", f"        masked = local[0] + {self.star!r} * (len(local) - 2) + local[-1]",
                  f'    return masked + "@" + {dom}']
        return "\n".join(lines) + "\n"

    LOCALS = ("maria", "jo", "a", "ab", "abc", "first.last", "x_y", "o'hara", "sales+eu", "J.Smith", "li")
    DOMAINS = ("example.com", "Mail.Example.ORG", "shop.co.uk", "GMAIL.com", "corp.io")

    def example_args(self, rng):
        return (f"{rng.choice(self.LOCALS)}@{rng.choice(self.DOMAINS)}",)

    def random_args(self, rng):
        r = rng.random()
        loc, dom = rng.choice(self.LOCALS), rng.choice(self.DOMAINS)
        if r < 0.08:
            a = f"{loc}@"
        elif r < 0.14:
            a = f"@{dom}"
        elif r < 0.2:
            a = f"{loc}.{dom}"
        elif r < 0.3:
            a = f'"{loc}@team"@{dom}'
        else:
            a = f"{loc}@{dom}"
        return (rng.choice(("", " ", "\t")) + a + rng.choice(("", " ", "\n")),)

    def boundary_args(self, rng, per_rule):
        return [("ab@Example.com",), ("a@b.co",), ("abc@X.org",), ("",), ("no-at-sign",), ("a@b@C.com",)]


class Slugify(Helper):
    entry = "slugify"
    supports = ("boundary", "noisy_input")
    MUTS = (("detail", "does not strip a trailing hyphen after cutting"),
            ("noisy", "keeps non-ASCII letters (str.isalnum)"),
            ("obo", "cuts to max_len - 1 characters"))

    def __init__(self, rng, level, kn, edge_kind):
        self.max_len = rng.randint(12, 30)

    def signature(self):
        return "slugify(title)"

    def spec(self):
        m = self.max_len
        return "\n".join([
            "Our CMS needs URL slugs for blog post titles. Write a Python function `slugify(title)`:",
            "",
            "- Lowercase the title.",
            "- Every run of one or more characters that are not a-z or 0-9 (this includes accented letters such as "
            "\"é\", spaces and punctuation) becomes a single \"-\".",
            "- Remove \"-\" from both ends.",
            f"- If the result is longer than {m} characters, keep only its first {m} characters, then remove any "
            "\"-\" from the end again.",
            "- Return the slug (it may be the empty string).",
        ])

    def run(self, args):
        s = args[0].lower()
        out, prev_dash = [], False
        for ch in s:
            if ("a" <= ch <= "z") or ("0" <= ch <= "9"):
                out.append(ch)
                prev_dash = False
            elif not prev_dash:
                out.append("-")
                prev_dash = True
        slug = "".join(out).strip("-")
        if len(slug) > self.max_len:
            slug = slug[: self.max_len].rstrip("-")
        return slug

    def source(self, order=None, muts=None, gmut=None):
        m = self.max_len
        lines = ["import re", "", "def slugify(title):"]
        if gmut == "noisy":
            lines += ['    s = "".join(c if c.isalnum() else "-" for c in title.lower())',
                      '    s = re.sub(r"-+", "-", s).strip("-")']
        else:
            lines += ['    s = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")']
        cut = m - 1 if gmut == "obo" else m
        lines += [f"    if len(s) > {m}:", f"        s = s[:{cut}]" + ("" if gmut == "detail" else '.rstrip("-")'),
                  "    return s"]
        return "\n".join(lines) + "\n"

    WORDS = ("Hello", "World", "10", "Tips", "for", "Café", "Owners", "C++", "&", "Python's", "Guide", "2024",
             "naïve", "Q&A", "--", "Über", "Fast!", "Budget:", "UI/UX", "a")

    def random_args(self, rng):
        words = [rng.choice(self.WORDS) for _ in range(rng.randint(1, 8))]
        return (rng.choice(("", " ", "!")) + " ".join(words) + rng.choice(("", " ", "?", "...")),)

    def boundary_args(self, rng, per_rule):
        m = self.max_len
        w = "abcdefghijklmnopqrstuvwxyz0123456789"
        return [("",), ("!!!",), (w[: m - 1] + " x",), (w[:m],), (w[: m + 1],), (w[:m - 1] + " " + w[:5],),
                ("Café Über naïve",)]


TIER1 = (Average, TidyName, SplitBill)
TIER2 = (CleanRow, BusinessDays, MaskEmail, Slugify)
POOLS = {1: TIER1, 2: TIER2}


@register("code_generation.helpers", task_type="code_generation", code=3, levels=(1, 2),
          description="small helper functions everyday and office users ask for; hidden edge and mistake tests")
def make(rng: random.Random, level: int) -> Draft:
    kn = LEVELS[level]
    for _attempt in range(10):
        cls = rng.choice(POOLS[level])
        edge_kind = rng.choice(cls.supports) if rng.random() < kn["edge_p"] else None
        dom = cls(rng, level, kn, edge_kind)
        built = assemble(dom, rng, kn, edge_kind)
        if built is None:
            continue
        parts = [dom.spec(), "", "Examples:"]
        for call, val in built.examples:
            parts.append(f"- `{call}` returns `{show_value(val)}`")
        parts += ["", f"{ASK} It will be called directly, like the examples, and the result compared exactly."]
        tags = (f"domain:{dom.entry}", f"wrong:{built.wrong.kind}")
        notes = (f"{len(built.tests)} hidden tests; {built.mutants_killed}/{built.mutants_total} plausible mistakes "
                 f"caught; wrong answer: {built.wrong.label}.")
        return Draft(
            prompt="\n".join(parts),
            grader={"type": "code", "entry": dom.entry, "tests": built.tests, "timeout_s": 10},
            reference=py_block(built.reference),
            wrong=py_block(built.wrong.src),
            max_tokens=kn["max_tokens"],
            case_class="edge" if edge_kind else "typical",
            edge_kind=edge_kind,
            tags=tags,
            notes=notes,
        )
    raise RuntimeError("code_generation.helpers: could not build an item")  # pragma: no cover
