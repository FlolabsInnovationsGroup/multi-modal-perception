"""What the ChatGPT and Claude adapters share: a ``conversations.json`` that is one list of conversations.

Both call the file the same, so the content decides whose it is. Everything that is not imported is
counted by reason in the diagnostics; nothing disappears silently.
"""

from __future__ import annotations

import re
from abc import abstractmethod
from collections import Counter
from collections.abc import Callable, Iterator, Sequence
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import Any

from memory.extraction.types import NormalizedMessage, NormalizedRecord
from memory.imports.base import AdapterError, ArchiveManifest, BaseMemoryAdapter, Checkpoint, UnsupportedFormat
from memory.imports.files import Refused, clean, is_safe, locate, read_array
from memory.settings import MemorySettings

PEEK_BYTES = 65536
MAX_ID_LENGTH = 255
# conversations.json, and the numbered parts of a large export: conversations-001.json
_FILE = re.compile(r"conversations(?:[-_ ]?\(?([0-9]{1,6})\)?)?\.json", re.IGNORECASE)
_LIST_START = re.compile(rb"(?:\xef\xbb\xbf)?\s*\[")


def text_id(value: object) -> str:
    """Raises ``ValueError`` when this cannot serve as an id."""
    if not isinstance(value, str) or not (name := clean(value)) or len(name) > MAX_ID_LENGTH:
        raise ValueError("no id")
    return name


def path_to_root(parents: dict[str, str | None], last: str) -> list[str]:
    """From the first message to ``last``, following the parents. A circle ends the walk."""
    path: dict[str, None] = {}
    current: str | None = last
    while current is not None and current in parents and current not in path:
        path[current] = None
        current = parents[current]
    return list(path)[::-1]


class ConversationsAdapter(BaseMemoryAdapter):
    """A subclass says how to recognise and read one conversation."""

    marker: str  # the key only this provider's conversations have
    title_key: str
    time_keys: tuple[str, str]  # created, updated
    read_time: Callable[[object], datetime]  # raises ``ValueError`` or ``OverflowError``

    def __init__(self, settings: MemorySettings | None = None) -> None:
        self._max_chars = (settings or MemorySettings.from_env()).import_max_file_mb * 1024 * 1024
        self._marker = re.compile(rb'"' + self.marker.encode() + rb'"\s*:')

    @abstractmethod
    def _conversation(self, item: dict[str, Any], found: Counter) -> tuple[str, list[NormalizedMessage]]:
        """``(id, messages)``, first message first. Raises ``ValueError`` when it cannot be read."""

    def _moment(self, value: object, found: Counter) -> datetime | None:
        if value is None:
            return None
        try:
            return self.read_time(value)
        except (ValueError, OverflowError):
            found["unreadable_time"] += 1
            return None

    def detect(self, entries: Sequence[str], peek: Callable[[str, int], bytes]) -> bool:
        for entry in entries:
            if not is_safe(entry) or not _FILE.fullmatch(entry.rpartition("/")[2]):
                continue
            try:
                start = peek(entry, PEEK_BYTES)
            except OSError:
                continue
            if _LIST_START.match(start) and self._marker.search(start):
                return True
        return False

    def validate(self, manifest: ArchiveManifest) -> ArchiveManifest:
        """Reads every conversations file once. The diagnostics count, by reason, all that will not be imported.

        A damaged file is left out whole. Raises plain ``AdapterError`` when the folder itself is missing:
        that says nothing about the export.
        """
        if not Path(manifest.root).is_dir():
            raise AdapterError("The folder of the unpacked export cannot be read.")
        files: list[str] = []
        found: Counter = Counter()
        seen: set[str] = set()
        for entry in self._sorted(manifest.entries):
            if not _FILE.fullmatch(entry.rpartition("/")[2]):
                found["other_file"] += 1
                continue
            in_file, ids = Counter(), set()
            try:
                for record in self._records(manifest.root, entry, seen, in_file):
                    ids.add(record.record_id)
            except Refused as exc:
                found[str(exc)] += 1
                continue
            found.update(in_file)
            seen |= ids
            if ids:
                files.append(entry)
            else:
                found["file_without_conversations"] += 1
        found["missing_part"] = self._missing_parts(manifest.entries)
        diagnostics = tuple(f"{count} {reason}" for reason, count in sorted(found.items()) if count)
        if not files:
            raise UnsupportedFormat(
                f"No {self.provider} conversations that can be imported. Found: {', '.join(diagnostics) or 'no files'}."
            )
        return replace(
            manifest,
            provider=self.provider,
            detected_files={f"conversations_{n}": entry for n, entry in enumerate(files, 1)},
            diagnostics=manifest.diagnostics + diagnostics,
        )

    def enumerate_records(
        self, manifest: ArchiveManifest, checkpoint: Checkpoint | None = None
    ) -> Iterator[tuple[NormalizedRecord, Checkpoint]]:
        """Needs the manifest that ``validate`` returned.

        Raises ``AdapterError`` when a file can no longer be read or the checkpoint belongs to
        another export: going on would skip or repeat records without anyone noticing.
        """
        if not manifest.detected_files:
            raise AdapterError("The manifest has no detected files. Call validate first.")
        done = checkpoint or Checkpoint(None, 0)
        position, last_id, seen = 0, None, set()
        for entry in self._sorted(manifest.detected_files.values()):
            try:
                for record in self._records(manifest.root, entry, seen, Counter()):
                    if position == max(done.position, 0) and last_id != done.last_record_id:
                        raise AdapterError("The checkpoint does not match this export.")
                    seen.add(record.record_id)
                    position, last_id = position + 1, record.record_id
                    if position > done.position:
                        yield record, Checkpoint(last_id, position)
            except Refused as exc:
                raise AdapterError(f"A detected file can no longer be used: {exc}.") from None
        if position < done.position or (position == done.position and last_id != done.last_record_id):
            raise AdapterError("The checkpoint does not match this export.")

    @staticmethod
    def _sorted(entries) -> list[str]:
        """By folder, then by number: part 2 comes before part 10. The same in every run."""

        def order(entry: str) -> tuple[str, int, str]:
            folder, _, name = entry.rpartition("/")
            match = _FILE.fullmatch(name)
            return folder, int(match[1]) if match and match[1] else -1, name

        return sorted(set(entries), key=order)

    @staticmethod
    def _missing_parts(entries: Sequence[str]) -> int:
        """Gaps in the numbers of a split export: 000 and 002 without 001."""
        parts: dict[str, set[int]] = {}
        for entry in entries:
            folder, _, name = entry.rpartition("/")
            if (match := _FILE.fullmatch(name)) and match[1]:
                parts.setdefault(folder, set()).add(int(match[1]))
        return sum(max(numbers) - min(numbers) + 1 - len(numbers) for numbers in parts.values())

    def _records(self, root: str, entry: str, seen: set[str], found: Counter) -> Iterator[NormalizedRecord]:
        """The conversations of one file. Raises ``Refused`` when the file cannot be read to its end."""
        path = locate(root, entry)
        here: set[str] = set()
        try:
            with path.open(encoding="utf-8-sig", errors="replace") as file:
                for item in read_array(file, self._max_chars):
                    record = self._record(item, entry, found)
                    if record is None:
                        continue
                    if record.record_id in seen or record.record_id in here:
                        found["repeated_conversation"] += 1
                        continue
                    here.add(record.record_id)
                    yield record
        except OSError:
            raise Refused("unreadable_file") from None

    def _record(self, item: object, entry: str, found: Counter) -> NormalizedRecord | None:
        if not isinstance(item, dict) or self.marker not in item:
            found["not_a_conversation"] += 1
            return None
        try:
            record_id, messages = self._conversation(item, found)
        except ValueError:
            found["malformed_conversation"] += 1
            return None
        if not messages:
            found["conversation_without_text"] += 1
            return None
        title = item.get(self.title_key)
        created, updated = (self._moment(item.get(key), found) for key in self.time_keys)
        return NormalizedRecord(
            record_id, self.provider, tuple(messages), clean(title) if isinstance(title, str) else "", created, updated, entry
        )
