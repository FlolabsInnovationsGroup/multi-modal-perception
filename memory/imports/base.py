"""The adapter interface, as pinned in the memory pack (04-INTERFACES 6).

One adapter per provider turns an export that is already unpacked into normalized records.
The records themselves are defined in ``memory.extraction.types``.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass

from memory.extraction.types import NormalizedRecord


@dataclass(frozen=True)
class Capabilities:
    provider: str
    adapter_version: str  # semver
    formats: tuple[str, ...]  # "zip", "json", "md"
    methods: tuple[str, ...]  # "archive_upload", "paste"
    limitations: tuple[str, ...]
    required_configuration: tuple[str, ...]


@dataclass(frozen=True)
class ArchiveManifest:
    provider: str
    root: str  # quarantine directory, already safely extracted
    entries: tuple[str, ...]  # relative paths, validated: no "..", no absolute, no symlinks
    detected_files: dict[str, str]  # logical name -> relative path
    diagnostics: tuple[str, ...]


@dataclass(frozen=True)
class Checkpoint:
    last_record_id: str | None
    position: int  # records already yielded


class AdapterError(Exception):
    """Messages never contain file names or content."""


class UnsupportedFormat(AdapterError):
    """This export cannot be imported. Trying again with the same file will not help."""


class BaseMemoryAdapter(ABC):
    provider: str
    version: str

    @abstractmethod
    def detect(self, entries: Sequence[str], peek: Callable[[str, int], bytes]) -> bool:
        """Whether this looks like an export of this provider.

        ``entries`` are relative paths; ``peek(path, n)`` returns the first n bytes. Never reads whole files.
        """

    @abstractmethod
    def validate(self, manifest: ArchiveManifest) -> ArchiveManifest:
        """The manifest with ``detected_files`` filled. Raises ``UnsupportedFormat`` when nothing is usable."""

    @abstractmethod
    def enumerate_records(
        self, manifest: ArchiveManifest, checkpoint: Checkpoint | None = None
    ) -> Iterator[tuple[NormalizedRecord, Checkpoint]]:
        """Records in a stable order. Resuming from a checkpoint never yields a record before it again."""

    @abstractmethod
    def capabilities(self) -> Capabilities:
        """What this adapter can and cannot import."""
