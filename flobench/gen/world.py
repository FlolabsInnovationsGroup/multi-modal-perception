"""A synthetic organisation shared by the qa.multihop and summarise.decisions generators.

The organisation is a set of *timelines*: who leads each team, which team owns each project,
where each person is based, and each project's approved budget. Every change is an `Event` with an
effective date and the date of the document that announced it. Some events never take effect
(cancelled changes, proposals that were not approved, conflicting claims in non-authoritative
documents); `Org.value_at` can be asked to apply them anyway (`mode`), which is how the QA generator
computes the answers a careless reader would give.

Everything is driven by the `rng` passed in, so the same seed gives the same organisation.
"""
from __future__ import annotations

import datetime as dt
import random
from dataclasses import dataclass, field
from typing import Optional

from flobench.gen.common import CITIES, COMPANY_SUFFIXES, COMPANY_WORDS, FIRST_NAMES, LAST_NAMES

YEAR = 2026
START = dt.date(YEAR, 1, 1)
DAY = dt.timedelta(days=1)

MONTHS = ("January", "February", "March", "April", "May", "June", "July", "August", "September",
          "October", "November", "December")
MONTH_ABBR = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")

# Team names share no word with each other, so "Answer: Platform" can never match another team.
TEAM_NAMES = ("Payments", "Search", "Mobile", "Identity", "Billing", "Growth", "Logistics", "Risk",
              "Infrastructure", "Pricing", "Onboarding", "Analytics")
# Project code names: birds, none of them a COMPANY_WORDS entry (so the company name never clashes).
PROJECT_WORDS = ("Osprey", "Heron", "Falcon", "Merlin", "Puffin", "Plover", "Curlew", "Lapwing", "Avocet",
                 "Bittern", "Dunlin", "Gannet", "Linnet", "Siskin", "Shrike", "Egret", "Starling", "Petrel")
# Suffixes that turn a project into a near-duplicate sibling ("Heron" vs "Heron Lite").
PROJECT_SUFFIXES = ("Lite", "II", "Mobile", "Core", "Next", "Edge")
NICKNAMES = ("Nessa", "Kit", "Bear", "Jojo", "Sparky", "Tink", "Moss", "Pip", "Dex", "Bee", "Fitz", "Lolo",
             "Ziggy", "Bram")

# Initials that read as words or departments ("IT will rotate..."): never used as aliases.
RESERVED_INITIALS = {"IT", "AS", "AT", "BE", "BY", "DO", "GO", "HE", "IN", "IS", "ME", "MY", "NO", "OF", "ON",
                     "OR", "SO", "TO", "UP", "US", "WE", "AI", "HR", "OK", "PM", "AM", "ID", "EU", "UK", "TV",
                     "QA", "PR", "IR"}

RELATIONS = {
    # relation: (domain, value type)
    "lead": ("team", "person"),
    "owner": ("project", "team"),
    "office": ("person", "city"),
    "budget": ("project", "money"),
}
MODES = ("truth", "initial", "latest", "docdate", "offbyone", "cancelled", "proposal", "conflict")


# ---------------------------------------------------------------- dates

def ordinal(n: int) -> str:
    if 11 <= n % 100 <= 13:
        return f"{n}th"
    suffix = {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
    return f"{n}{suffix}"


def fmt_date(day: dt.date, year: bool = True) -> str:
    """'15 March 2026' (or '15 March')."""
    s = f"{day.day} {MONTHS[day.month - 1]}"
    return f"{s} {day.year}" if year else s


def date_variants(day: dt.date) -> list[str]:
    """Ways a summary may write a date; compared case-insensitively as substrings."""
    m, a, n = MONTHS[day.month - 1], MONTH_ABBR[day.month - 1], day.day
    out = [f"{n} {m}", f"{m} {n}", f"{ordinal(n)} {m}", f"{ordinal(n)} of {m}", f"{n} {a}", f"{a} {n}",
           f"{a}. {n}", f"{ordinal(n)} {a}", day.isoformat(), f"{n:02d}/{day.month:02d}",
           f"{day.month:02d}/{n:02d}", f"{day.month}/{n}/", f"{n}/{day.month}/", f"{n}.{day.month:02d}."]
    if day.month == 9:
        out += [f"Sept {n}", f"{n} Sept", f"Sept. {n}"]
    return list(dict.fromkeys(out))


def random_day(rng: random.Random, lo: dt.date, hi: dt.date) -> dt.date:
    return lo + dt.timedelta(days=rng.randint(0, (hi - lo).days))


# ---------------------------------------------------------------- money

def money_text(v: int) -> str:
    return f"${v:,}"


# ---------------------------------------------------------------- people

@dataclass
class Person:
    first: str
    last: str
    initials: Optional[str] = None  # set only when unique in the organisation
    nickname: Optional[str] = None

    @property
    def name(self) -> str:
        return f"{self.first} {self.last}"

    def aliases(self) -> list[str]:
        return [a for a in (self.nickname, self.initials) if a]


def make_people(rng: random.Random, n: int, near_dup: int = 0) -> list[Person]:
    """n people with distinct full names. `near_dup` pairs share a first or a last name
    ("Ines Rossi" / "Ines Okafor"), so a reader must use the full name. Initials are kept only
    when no one else has the same initials."""
    if n > min(len(FIRST_NAMES), len(LAST_NAMES)):
        raise ValueError("too many people")
    firsts = rng.sample(FIRST_NAMES, n)
    lasts = rng.sample(LAST_NAMES, n)
    for i in range(min(near_dup, n // 2)):
        a, b = 2 * i, 2 * i + 1
        if rng.random() < 0.5:
            firsts[b] = firsts[a]
        else:
            lasts[b] = lasts[a]
    people = [Person(f, l) for f, l in zip(firsts, lasts)]
    order = list(range(n))
    rng.shuffle(order)
    people = [people[i] for i in order]
    counts: dict[str, int] = {}
    for p in people:
        ini = p.first[0] + p.last[0]
        counts[ini] = counts.get(ini, 0) + 1
    for p in people:
        ini = p.first[0] + p.last[0]
        if counts[ini] == 1 and ini not in RESERVED_INITIALS:
            p.initials = ini
    return people


# ---------------------------------------------------------------- organisation

@dataclass
class Event:
    eid: int
    rel: str
    entity: str
    value: object
    eff: dt.date
    doc_date: dt.date
    status: str = "ok"  # ok | cancelled | proposal | conflict
    immediate: bool = False  # announced "with immediate effect" (eff == doc_date)
    cancel_date: Optional[dt.date] = None  # for status cancelled
    target: Optional[int] = None  # for status conflict: eid of the register event it contradicts


@dataclass
class Org:
    company: str
    people: list[Person]
    teams: list[str]
    team_office: dict[str, str]
    projects: list[str]
    siblings: dict[str, str]  # project -> near-duplicate project
    offices: list[str]
    initial: dict[tuple[str, str], object]
    events: list[Event] = field(default_factory=list)

    # -- lookups
    def person(self, name: str) -> Person:
        for p in self.people:
            if p.name == name:
                return p
        raise KeyError(name)

    def domain(self, rel: str) -> list[str]:
        kind = RELATIONS[rel][0]
        return {"team": self.teams, "project": self.projects, "person": [p.name for p in self.people]}[kind]

    def changes(self, rel: str, entity: str, mode: str = "truth") -> list[tuple[dt.date, object]]:
        """(date it takes effect, value) for the events that count under `mode`, in date order."""
        conflicts = {e.target: e for e in self.events if e.status == "conflict"} if mode == "conflict" else {}
        out = []
        for e in self.events:
            if e.rel != rel or e.entity != entity:
                continue
            if e.status == "ok":
                if e.eid in conflicts:
                    c = conflicts[e.eid]
                    out.append((c.eff, e.eid, c.value))
                    continue
                when = e.doc_date if mode == "docdate" else e.eff + DAY if mode == "offbyone" else e.eff
                out.append((when, e.eid, e.value))
            elif e.status == mode and mode in ("cancelled", "proposal"):
                out.append((e.eff, e.eid, e.value))
        out.sort(key=lambda t: (t[0], t[1]))
        return [(w, v) for w, _, v in out]

    def value_at(self, rel: str, entity: str, day: dt.date, mode: str = "truth") -> object:
        val = self.initial[(rel, entity)]
        if mode == "initial":
            return val
        for when, v in self.changes(rel, entity, mode):
            if mode == "latest" or when <= day:
                val = v
        return val

    def holder(self, rel: str, value: object, day: dt.date, mode: str = "truth") -> Optional[str]:
        """The one entity whose `rel` equals `value` on `day` (None when there is not exactly one)."""
        hits = [e for e in self.domain(rel) if self.value_at(rel, e, day, mode) == value]
        return hits[0] if len(hits) == 1 else None

    def next_eid(self) -> int:
        return max((e.eid for e in self.events), default=0) + 1

    def busy_dates(self, rel: str, entity: str) -> set[dt.date]:
        return {e.eff for e in self.events if e.rel == rel and e.entity == entity}


def _new_value(rng: random.Random, org: Org, rel: str, entity: str, day: dt.date) -> object:
    cur = org.value_at(rel, entity, day - DAY)
    if rel == "lead":
        leading = {org.value_at("lead", t, day) for t in org.teams} | {org.value_at("lead", t, day - DAY) for t in org.teams}
        pool = [p.name for p in org.people if p.name not in leading]
        return rng.choice(pool) if pool else None
    if rel == "owner":
        return rng.choice([t for t in org.teams if t != cur])
    if rel == "office":
        return rng.choice([c for c in org.offices if c != cur])
    # budget: up or down 5-35%, a multiple of 5,000, never equal to any value it has had
    seen = {v for _, v in org.changes(rel, entity, "truth")} | {org.initial[(rel, entity)]}
    for _ in range(50):
        factor = 1 + rng.choice((-1, 1)) * rng.uniform(0.05, 0.35)
        v = max(60_000, int(round(cur * factor / 5_000)) * 5_000)
        if v not in seen:
            return v
    return None


def build_org(
    rng: random.Random,
    *,
    n_people: int,
    n_teams: int,
    n_projects: int,
    n_offices: int,
    n_events: int,
    near_dup_projects: int = 0,
    near_dup_people: int = 0,
    n_nicknames: int = 0,
    n_cancelled: int = 0,
    n_proposals: int = 0,
    immediate_rate: float = 0.15,
    backdated_rate: float = 0.0,
    max_lag: int = 21,
    last_day: dt.date = dt.date(YEAR, 11, 30),
) -> Org:
    company = f"{rng.choice(COMPANY_WORDS)} {rng.choice(COMPANY_SUFFIXES)}"
    offices = rng.sample(CITIES, n_offices)
    teams = rng.sample(TEAM_NAMES, n_teams)
    team_office = {t: rng.choice(offices) for t in teams}
    n_base = n_projects - near_dup_projects
    bases = rng.sample(PROJECT_WORDS, n_base)
    projects = list(bases)
    siblings: dict[str, str] = {}
    for base in bases[:near_dup_projects]:
        sib = f"{base} {rng.choice(PROJECT_SUFFIXES)}"
        projects.append(sib)
        siblings[base], siblings[sib] = sib, base
    rng.shuffle(projects)
    people = make_people(rng, n_people, near_dup_people)
    for p, nick in zip(rng.sample(people, min(n_nicknames, len(people))), rng.sample(NICKNAMES, n_nicknames)):
        p.nickname = nick

    initial: dict[tuple[str, str], object] = {}
    for t, p in zip(teams, rng.sample(people, n_teams)):
        initial[("lead", t)] = p.name
    for pr in projects:
        initial[("owner", pr)] = rng.choice(teams)
        initial[("budget", pr)] = rng.randrange(120_000, 2_400_000, 5_000)
    for p in people:
        initial[("office", p.name)] = rng.choice(offices)
    org = Org(company, people, teams, team_office, projects, siblings, offices, initial)

    lo = START + dt.timedelta(days=20)
    days = sorted(rng.sample(range((last_day - lo).days + 1), n_events))
    weights = {"lead": 3, "owner": 3, "office": 2, "budget": 3}
    rels = list(weights)
    for off in days:
        eff = lo + dt.timedelta(days=off)
        for _ in range(10):
            rel = rng.choices(rels, [weights[r] for r in rels])[0]
            entity = rng.choice(org.domain(rel))
            if eff in org.busy_dates(rel, entity):
                continue
            value = _new_value(rng, org, rel, entity, eff)
            if value is None:
                continue
            org.events.append(_announce(rng, org.next_eid(), rel, entity, value, eff, immediate_rate,
                                        backdated_rate, max_lag))
            break

    # Changes that never happen: cancelled before they take effect, or proposed and not approved.
    for status, n in (("cancelled", n_cancelled), ("proposal", n_proposals)):
        for _ in range(n):
            for _ in range(20):
                rel = rng.choice(rels)
                entity = rng.choice(org.domain(rel))
                eff = random_day(rng, START + dt.timedelta(days=40), last_day)
                if eff in org.busy_dates(rel, entity):
                    continue
                value = _new_value(rng, org, rel, entity, eff)
                if value is None or value == org.value_at(rel, entity, eff):
                    continue
                lag = rng.randint(6, 30)
                doc_date = max(START + dt.timedelta(days=2), eff - dt.timedelta(days=lag))
                ev = Event(org.next_eid(), rel, entity, value, eff, doc_date, status=status)
                if status == "cancelled":
                    if (eff - doc_date).days < 3:
                        continue
                    ev.cancel_date = doc_date + dt.timedelta(days=rng.randint(1, (eff - doc_date).days - 1))
                org.events.append(ev)
                break
    return org


def _announce(rng, eid, rel, entity, value, eff, immediate_rate, backdated_rate, max_lag) -> Event:
    r = rng.random()
    if r < immediate_rate:
        return Event(eid, rel, entity, value, eff, eff, immediate=True)
    if r < immediate_rate + backdated_rate:
        return Event(eid, rel, entity, value, eff, eff + dt.timedelta(days=rng.randint(3, 15)))
    doc_date = max(START + dt.timedelta(days=2), eff - dt.timedelta(days=rng.randint(1, max_lag)))
    return Event(eid, rel, entity, value, eff, doc_date)
