"""Spaces: the area of life a memory belongs to (Academics, Work, ...).

The list is not fixed. The caller sends the user's current spaces; the model picks one or
proposes a new one, and this module decides what is accepted. Creating the space, asking the
user and deciding who may read it belong to the FloBrain backend.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass

OTHER = "other"
MAX_KEY_LENGTH = 32  # of a new space: the backend's category column
MAX_NAME_LENGTH = 64  # of a space the user already has
MAX_DESCRIPTION_LENGTH = 120


@dataclass(frozen=True)
class Space:
    key: str
    description: str = ""


# For a user who has no spaces yet (memory guide of 21 December, page 23).
STARTER_SPACES = (
    Space("about_me", "name, role, how the user likes answers"),
    Space("academics", "courses, homework, exams"),
    Space("work", "projects, colleagues, decisions"),
    Space("home", "family, household, plans"),
    Space("health", "sleep, injuries, check-ups"),
    Space("money", "bills, budget, purchases"),
    Space(OTHER, "not sorted yet"),
)


def space_key(name: object) -> str:
    """'About Me!' -> 'about_me'. Empty when nothing usable is left. Works for every script."""
    if not isinstance(name, str):
        return ""
    signs = []
    for ch in unicodedata.normalize("NFKC", name).casefold():
        kind = unicodedata.category(ch)
        # M: vowel signs and accents belong to the letter before them. Cf: invisible joiners.
        signs.append(ch if ch.isalnum() or kind[0] == "M" else "" if kind == "Cf" else "_")
    key = re.sub("_+", "_", "".join(signs)).strip("_")
    return key if len(key) <= MAX_KEY_LENGTH and any(ch.isalpha() for ch in key) else ""


def _forms(key: str) -> set[str]:
    """The key and its possible singulars: hobbies -> hobby, movies -> movie, boxes -> box.

    Only stems of four letters or more, so that news stays apart from new, and Mars from mar.
    """
    stems = {key[: -len(end)] + new for end, new in (("s", ""), ("es", ""), ("ies", "y")) if key.endswith(end)}
    return {key} | {stem for stem in stems if len(stem) >= 4 and not key.endswith("ss")}


class SpaceBook:
    """The spaces known during one extraction, including those proposed so far.

    The user's own spaces keep their name exactly as the caller sent it.
    """

    def __init__(self, spaces: Iterable[Space] | None = None, *, max_new: int = 0) -> None:
        self._spaces: dict[str, Space] = {}
        self._exact: dict[str, str] = {}  # how a name may be written -> the space
        self._by_key: dict[str, str] = {}
        self._new: list[str] = []
        self._max_new = max_new
        for space in STARTER_SPACES if spaces is None else spaces:
            name = space.key.strip()
            if not name or len(name) > MAX_NAME_LENGTH or name.casefold() in self._exact:
                raise ValueError(f"every space needs its own name of 1 to {MAX_NAME_LENGTH} characters")
            self._add(Space(name, " ".join(space.description.split())[:MAX_DESCRIPTION_LENGTH]))
        self._other = self._by_key.get(OTHER, OTHER)
        if self._other not in self._spaces:
            self._add(Space(OTHER, "not sorted yet"))

    def _add(self, space: Space) -> None:
        self._spaces[space.key] = space
        self._exact[space.key.casefold()] = space.key
        if key := space_key(space.key):
            self._by_key.setdefault(key, space.key)

    @property
    def spaces(self) -> tuple[Space, ...]:
        return tuple(self._spaces.values())

    @property
    def new_spaces(self) -> tuple[str, ...]:
        return tuple(self._new)

    def _known(self, name: str, key: str) -> str | None:
        found = self._exact.get(name.strip().casefold()) or self._by_key.get(key)
        if found or not key:
            return found
        forms = _forms(key)
        return next((name for other, name in self._by_key.items() if forms & _forms(other)), None)

    def resolve(self, name: object) -> tuple[str, bool]:
        """``(space, is_new)``. Missing, unusable or too many new names become ``other``."""
        key = space_key(name)
        known = self._known(name, key) if isinstance(name, str) else None
        if known:
            return known, known in self._new
        if not key or len(self._new) >= self._max_new:
            return self._other, False
        self._add(Space(key, "proposed in this import"))
        self._new.append(key)
        return key, True
