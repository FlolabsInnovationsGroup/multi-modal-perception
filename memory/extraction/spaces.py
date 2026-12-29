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
MAX_KEY_LENGTH = 32  # the backend's category column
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
    """'About Me!' -> 'about_me'. Empty when nothing usable is left."""
    if not isinstance(name, str):
        return ""
    text = unicodedata.normalize("NFKC", name).casefold()
    key = re.sub(r"[\W_]+", "_", text).strip("_")
    return key if len(key) <= MAX_KEY_LENGTH and any(ch.isalpha() for ch in key) else ""


def _loose(key: str) -> str:
    """Singular and plural count as the same space: 'hobby' and 'hobbies'."""
    if key.endswith("ies") and len(key) > 4:
        return key[:-3] + "y"
    return key[:-1] if key.endswith("s") and not key.endswith("ss") and len(key) > 3 else key


class SpaceBook:
    """The spaces known during one extraction, including those proposed so far."""

    def __init__(self, spaces: Iterable[Space] | None = None, *, max_new: int = 0) -> None:
        self._spaces: dict[str, Space] = {}
        self._by_loose: dict[str, str] = {}
        self._new: list[str] = []
        self._max_new = max_new
        for space in STARTER_SPACES if spaces is None else spaces:
            key = space_key(space.key)
            if not key:
                raise ValueError("a space needs a name of 1 to 32 letters or digits")
            self._add(Space(key, " ".join(space.description.split())[:MAX_DESCRIPTION_LENGTH]))
        if OTHER not in self._spaces:
            self._add(Space(OTHER, "not sorted yet"))

    def _add(self, space: Space) -> None:
        self._spaces.setdefault(space.key, space)
        self._by_loose.setdefault(_loose(space.key), space.key)

    @property
    def spaces(self) -> tuple[Space, ...]:
        return tuple(self._spaces.values())

    @property
    def new_spaces(self) -> tuple[str, ...]:
        return tuple(self._new)

    def resolve(self, name: object) -> tuple[str, bool]:
        """``(space, is_new)``. Missing, unusable or too many new names become ``other``."""
        key = space_key(name)
        if not key:
            return OTHER, False
        known = key if key in self._spaces else self._by_loose.get(_loose(key))
        if known:
            return known, known in self._new
        if len(self._new) >= self._max_new:
            return OTHER, False
        self._add(Space(key, "proposed in this import"))
        self._new.append(key)
        return key, True
