"""Small shared helpers for generators. Read-only for generator authors: keep extras in your own module."""
from __future__ import annotations

import random
from decimal import ROUND_HALF_UP, Decimal

FIRST_NAMES = (
    "Amara", "Bilal", "Chen", "Dara", "Elif", "Farah", "Goran", "Hana", "Ibrahim", "Jonas", "Kavya", "Lucia",
    "Mateo", "Nadia", "Oskar", "Priya", "Quentin", "Rania", "Sven", "Tariq", "Uma", "Viktor", "Wen", "Ximena",
    "Yusuf", "Zara", "Aiko", "Bruno", "Camila", "Dmitri", "Esther", "Femi", "Greta", "Hiro", "Ines", "Jamal",
)
LAST_NAMES = (
    "Abbasi", "Berg", "Castillo", "Dubois", "Eze", "Fischer", "Gupta", "Haddad", "Ivanova", "Jensen", "Kim",
    "Lindqvist", "Moreau", "Nakamura", "Okafor", "Petrov", "Qureshi", "Rossi", "Shah", "Tanaka", "Usman",
    "Varga", "Wright", "Xu", "Yilmaz", "Zielinski",
)
CITIES = (
    "Lisbon", "Nairobi", "Osaka", "Toronto", "Krakow", "Lahore", "Bogota", "Tallinn", "Accra", "Hanoi",
    "Porto", "Lyon", "Dubai", "Seoul", "Austin", "Leeds", "Perth", "Ghent",
)
COMPANY_WORDS = (
    "Apex", "Birch", "Cobalt", "Delta", "Ember", "Fjord", "Granite", "Harbor", "Iris", "Juniper", "Kestrel",
    "Lumen", "Meridian", "Nimbus", "Orchid", "Pinnacle", "Quarry", "Ridge", "Summit", "Tidal",
)
COMPANY_SUFFIXES = ("Labs", "Logistics", "Foods", "Systems", "Health", "Energy", "Textiles", "Analytics")


def people(rng: random.Random, n: int) -> list[str]:
    """n distinct full names, no repeated first or last name (so either half identifies the person)."""
    if n > min(len(FIRST_NAMES), len(LAST_NAMES)):
        raise ValueError("too many people")
    firsts = rng.sample(FIRST_NAMES, n)
    lasts = rng.sample(LAST_NAMES, n)
    return [f"{a} {b}" for a, b in zip(firsts, lasts)]


def companies(rng: random.Random, n: int) -> list[str]:
    words = rng.sample(COMPANY_WORDS, n)
    return [f"{w} {rng.choice(COMPANY_SUFFIXES)}" for w in words]


def round_half_up(x: float | Decimal, places: int = 2) -> Decimal:
    """Round the way people and accountants do (2.345 -> 2.35), not banker's rounding."""
    q = Decimal(1).scaleb(-places)
    return Decimal(str(x)).quantize(q, rounding=ROUND_HALF_UP)


def money(x: float | Decimal, symbol: str = "$") -> str:
    """$1,234.50 style."""
    d = round_half_up(x, 2)
    sign = "-" if d < 0 else ""
    return f"{sign}{symbol}{abs(d):,.2f}"
