"""Data shapes of chat history, and the store the FloBrain backend implements."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True)
class Turn:
    """One message. ``text`` never holds the text of an attachment, only what was typed or answered."""

    turn_id: str
    role: str  # "assistant"; anything else is shown to the model as "user", never as "system"
    text: str
    attachments: tuple[str, ...] = ()  # file names
    cut: bool = False  # set by ``assemble`` when only the start of the text fitted


@dataclass(frozen=True)
class Summary:
    turn_ids: tuple[str, ...]  # every turn it covers, oldest first
    text: str
    cut: bool = False
    cut_turn_ids: tuple[str, ...] = ()  # turns too long to be read to their end: details there are missing

    @property
    def first_turn_id(self) -> str:
        return self.turn_ids[0]

    @property
    def last_turn_id(self) -> str:
        return self.turn_ids[-1]


@dataclass(frozen=True)
class DocumentChunk:
    """A part of an attachment that matched the question."""

    chunk_id: str
    file_name: str
    text: str
    cut: bool = False


@dataclass(frozen=True)
class DocumentPiece:
    """A part of an attachment as it is stored. ``document[start:end] == text`` always holds."""

    start: int
    end: int
    text: str


@dataclass(frozen=True)
class HistoryBundle:
    recent: tuple[Turn, ...]  # oldest first, without gaps
    summaries: tuple[Summary, ...]  # oldest first
    recalled: tuple[Turn, ...]  # best match first
    files: tuple[str, ...]
    documents: tuple[DocumentChunk, ...]  # best match first
    tokens: int  # of the messages ``render`` returns: roles, texts and wrapping
    left_out: dict[str, int]  # loaded but not included, by source; what was never loaded is not counted
    failed: tuple[str, ...]  # sources that could not be read: "recent", "summaries", "recalled", "documents"


class HistoryStore(Protocol):
    """Reads one chat. Permission is checked before a store is made, and a store returns only text
    that may go to the model that answers the question."""

    async def turns_before(self, turn_id: str | None, limit: int) -> Sequence[Turn]:
        """Newest first, at most ``limit``. Fewer means the chat starts there. ``None``: from the end."""

    async def summaries_before(self, turn_id: str | None, limit: int) -> Sequence[Summary]:
        """Summaries that cover a turn before this one, newest first. Never one that covers a deleted turn."""

    async def search_turns(self, question: str, before_turn_id: str | None, limit: int) -> Sequence[Turn]:
        """Turns before this one that match the question, best first."""

    async def search_documents(self, question: str, limit: int) -> Sequence[DocumentChunk]:
        """Parts of this chat's attachments that match the question, best first."""
