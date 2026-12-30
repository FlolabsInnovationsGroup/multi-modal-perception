"""Shared words between a part of the question and a text, for one request.

The rules for "covered", "enough", "fits" and the score without a model all compare the same few parts with the
same rows, again and again. So every text is taken apart once and remembered for as long as the request lasts.
Never longer: a Matcher belongs to one request, and no text of a user outlives it here.
"""
from __future__ import annotations

from typing import Iterable

from .. import textutil
from ..contracts import ContextItem
from ..settings import RetrievalSettings


def says(text: str, phrases: Iterable[str]) -> bool:
    """The text holds one of these words or phrases as whole words: "A-1" is not in "A-17". The phrases are written as
    `textutil.words` gives them."""
    said = f" {' '.join(textutil.words(text))} "
    return any(f" {phrase} " in said for phrase in phrases)


class Matcher:
    def __init__(self, cfg: RetrievalSettings) -> None:
        self.cfg = cfg
        self._stop = frozenset(cfg.stopwords)
        self._stems: dict[str, frozenset[str]] = {}

    def stems(self, text: str) -> frozenset[str]:
        """The stems of the words that carry meaning in a text."""
        found = self._stems.get(text)
        if found is None:
            found = self._stems[text] = frozenset(textutil.content_stems(text, self._stop))
        return found

    def overlap(self, part: str, text: str) -> float:
        """Share of the part's content words that the text holds: 0..1."""
        wanted = self.stems(part)
        return len(wanted & self.stems(text)) / len(wanted) if wanted else 0.0

    def holds(self, part: str, item: ContextItem) -> bool:
        """The item, with the file and heading it stands under, holds enough of the part's content words. Of one or two
        it has to hold them all: one word of "when do we leave for the camp" stands in many a row about something else."""
        few = len(self.stems(part)) <= self.cfg.cover_all_words
        return self.overlap(part, f"{item.cite} {item.text}") >= (1.0 if few else self.cfg.cover_min_overlap)
