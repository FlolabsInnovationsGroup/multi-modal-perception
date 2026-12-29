"""Google Takeout, "My Activity" of "Gemini Apps" in JSON (memory pack S3.3). Beta.

Google documents how to get this export and the general My Activity fields, but not the Gemini
layout. What is read here is what several public open-source importers agree on; it has not been
checked against a real export:

- the file is one flat list, one item per prompt, each with ``header``, ``products``, ``title``, ``time``;
- ``title`` is a label and the prompt, "Prompted ..." in English, with the label translated elsewhere;
- ``safeHtmlItem[].html`` is Gemini's answer. Google often leaves it out.

Those importers disagree about ``subtitles`` and about links that would group a conversation, so
neither is used: every item becomes its own record.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections import Counter
from collections.abc import Callable, Iterator, Sequence
from dataclasses import replace
from datetime import datetime, timezone
from html import unescape
from itertools import chain
from pathlib import Path

from memory.extraction.types import NormalizedMessage, NormalizedRecord
from memory.imports.base import (
    AdapterError,
    ArchiveManifest,
    BaseMemoryAdapter,
    Capabilities,
    Checkpoint,
    UnsupportedFormat,
)
from memory.settings import MemorySettings

PEEK_BYTES = 4096  # enough for the first activity item

# The brand stays "Gemini" in translated product and folder names; the words around it change.
_GEMINI = re.compile(r"(?<![a-z0-9])gemini(?![a-z0-9])", re.IGNORECASE)
_ACTIVITY_START = re.compile(rb'(?:\xef\xbb\xbf)?\s*\[.*?"(?:header|products|title)"\s*:', re.DOTALL)
_GEMINI_START = re.compile(rb'"(?:header|products)"\s*:\s*\[?\s*"[^"]*gemini', re.IGNORECASE)
_HTML_PRODUCT = re.compile(rb'mdl-typography--title">([^<>]*)')
_DRIVE_FOLDERS = frozenset({"drive", "google drive", "my drive"})  # the user's own files, whatever they look like
_PROMPT_LABEL = re.compile(r"Prompted\s+")
_OTHER_EVENT = re.compile(r"Used\s")  # opening a feature, not something the user wrote
_UNSTORABLE = re.compile("[\x00\ud800-\udfff]")  # not valid in UTF-8 text columns

# Every alternative runs to its end mark or to the end of the text, so the scan is one pass.
_TOKEN = re.compile(
    r"""<!--(?:-?>|.*?(?:-->|\Z))
    |<(?P<raw>script|style)(?=[\s/>]).*?(?:</(?P=raw)[^>]*(?:>|\Z)|\Z)
    |</?(?P<tag>[a-z][^\s/>]*)(?:=\s*(?:"[^"]*(?:"|\Z)|'[^']*(?:'|\Z))|[^>])*+(?:>|\Z)
    |<[!?/][^>]*(?:>|\Z)""",
    re.IGNORECASE | re.DOTALL | re.VERBOSE,
)
_BLOCKS = frozenset("p h1 h2 h3 h4 h5 h6 pre ul ol dl table blockquote hr section article".split())
_LINES = frozenset("div tr dt dd".split())


class _Refused(Exception):
    """A file that is not read. The message is a reason code."""


def _clean(text: str) -> str:
    return _UNSTORABLE.sub("\ufffd", text).strip()


def html_to_text(markup: str) -> str:
    """The visible text. Tags, attributes, comments, scripts and styles are dropped.

    Not ``html.parser``: its time grows with the square of the length on markup that is never
    closed, so one crafted answer could block an import. Raises ``ValueError`` when unreadable.
    """
    parts, pre, position = ["\n"], False, 0
    for token in chain(_TOKEN.finditer(markup), (None,)):
        text = unescape(markup[position : token.start() if token else None])
        if not pre:
            text = re.sub(r"\s+", " ", text)
            text = text.lstrip() if parts[-1].endswith((" ", "\n")) else text
        if text:
            parts.append(text)
        if not token:
            break
        position, tag, opens = token.end(), (token["tag"] or "").lower(), not token[0].startswith("</")
        fresh_line, bullet = parts[-1].endswith("\n"), parts[-1] in ("- ", "\n- ")
        if tag == "li":
            parts.append(("- " if fresh_line else "\n- ") if opens else "\n")
        elif tag in _BLOCKS and not bullet:
            parts.append("\n\n")
        elif tag == "br" or (tag in _LINES and not fresh_line and not bullet):
            parts.append("\n")
        elif tag in ("td", "th") and opens and not fresh_line:
            parts.append(" | ")
        elif tag == "sup" and opens:
            parts.append("^")  # 10<sup>6</sup> is not 106
        if tag == "pre":
            pre = opens
    lines = "\n".join(line.rstrip() for line in "".join(parts).split("\n"))
    return _clean(re.sub(r"\n{3,}", "\n\n", lines))


def _is_safe(entry: str) -> bool:
    """A plain relative path. A colon covers drive letters and Windows alternate streams."""
    return not any(ch in entry for ch in "\\:\x00") and all(part not in ("", ".", "..") for part in entry.split("/"))


def _in_drive(entry: str) -> bool:
    return any(folder.casefold() in _DRIVE_FOLDERS for folder in entry.split("/")[:-1])


def _is_gemini_item(item: dict) -> bool:
    """By product, never by title or link: a visit to Gemini in Chrome is Chrome activity.

    Raises ``ValueError`` when the item does not say what product it belongs to.
    """
    names = item.get("products") or [item.get("header")]
    if not isinstance(names, list) or not all(isinstance(name, str) for name in names):
        raise ValueError("no product")
    return any(_GEMINI.search(name) for name in names)


def _answer(item: dict) -> str:
    """Gemini's answer as plain text, empty when Google left it out. Raises ``ValueError`` when unreadable."""
    parts = item.get("safeHtmlItem") or []
    if not isinstance(parts, list) or not all(isinstance(p, dict) and isinstance(p.get("html"), str) for p in parts):
        raise ValueError("unexpected answer")
    return "\n\n".join(filter(None, (html_to_text(part["html"]) for part in parts)))


def _timestamp(value: object) -> datetime:
    """Raises ``ValueError`` or ``OverflowError`` unless this is a moment with a time zone that exists in UTC."""
    moment = datetime.fromisoformat(value) if isinstance(value, str) else None
    if moment is None or moment.tzinfo is None:
        raise ValueError("not a timestamp")
    moment.astimezone(timezone.utc)  # a store does this too, and must not fail on year 0 or 10000
    return moment


def _record(prompt: str, answer: str, timestamp: datetime | None) -> NormalizedRecord:
    """The id comes from the content alone, so it is the same in every run and every later export."""
    content = json.dumps([prompt, answer, timestamp.isoformat() if timestamp else None])
    record_id = "gemini-" + hashlib.sha256(content.encode()).hexdigest()[:32]
    question = NormalizedMessage(f"{record_id}-prompt", "user", prompt, timestamp)
    reply = NormalizedMessage(f"{record_id}-answer", "assistant", answer, timestamp, question.message_id)
    return NormalizedRecord(record_id, "gemini", (question, reply) if answer else (question,))


def _records(items: list, seen: set[str], found: Counter) -> Iterator[NormalizedRecord]:
    """The prompts in one activity file, in file order. Everything left out is counted in ``found``."""
    ours = []
    for item in items:
        try:
            if not isinstance(item, dict):
                raise ValueError("not an item")
            if not _is_gemini_item(item):
                found["other_product_item"] += 1
                continue
            if not isinstance(item.get("title"), str):
                raise ValueError("no title")
        except ValueError:
            found["malformed_item"] += 1
        else:
            ours.append(item)
    english = any(_PROMPT_LABEL.match(item["title"]) for item in ours)
    for item in ours:
        title, answer, timestamp = item["title"], "", None
        try:
            answer = _answer(item)
        except ValueError:
            found["unreadable_answer"] += 1
        label = _PROMPT_LABEL.match(title)
        # Without the English label, only an answer shows that the title is a prompt, even one without readable text.
        if not label and (english or not item.get("safeHtmlItem") or _OTHER_EVENT.match(title)):
            found["not_a_prompt"] += 1
            continue
        prompt = _clean(title[label.end() :] if label else title)
        if not prompt:
            found["malformed_item"] += 1
            continue
        if item.get("time") is not None:
            try:
                timestamp = _timestamp(item["time"])
            except (ValueError, OverflowError):
                found["unreadable_time"] += 1
        record = _record(prompt, answer, timestamp)
        if record.record_id in seen:
            found["repeated_item"] += 1
            continue
        found["translated_label_kept"] += not label
        seen.add(record.record_id)
        yield record


class GeminiAdapter(BaseMemoryAdapter):
    provider = "gemini"
    version = "0.1.0"

    def __init__(self, settings: MemorySettings | None = None) -> None:
        self._max_bytes = (settings or MemorySettings.from_env()).import_max_file_mb * 1024 * 1024

    def capabilities(self) -> Capabilities:
        return Capabilities(
            provider=self.provider,
            adapter_version=self.version,
            formats=("zip", "json"),
            methods=("archive_upload",),
            limitations=(
                "Beta: the format is not documented by Google and was not checked against a real export.",
                "Only Google Takeout, My Activity, Gemini Apps, exported as JSON. HTML is not supported.",
                "Gems, saved info, Gemini memory and attached files are not imported.",
                "Every prompt is its own record: the export does not reliably group conversations.",
                "In languages other than English the label Google puts before a prompt stays in the text, "
                "and prompts whose answer Google left out are not imported.",
                "Google may leave out answers; those records contain only the prompt.",
            ),
            required_configuration=(),
        )

    def detect(self, entries: Sequence[str], peek: Callable[[str, int], bytes]) -> bool:
        """Also true for a Gemini export we cannot import, so that ``validate`` can say why."""
        for entry in entries:
            if not _is_safe(entry) or _in_drive(entry):
                continue
            name = entry.lower()
            if name.endswith((".html", ".htm")) and _GEMINI.search(entry.rpartition("/")[0]):
                return True
            if name.endswith(".json"):
                try:
                    start = peek(entry, PEEK_BYTES)
                except OSError:
                    continue
                if _ACTIVITY_START.match(start) and (_GEMINI.search(entry) or _GEMINI_START.search(start)):
                    return True
        return False

    def validate(self, manifest: ArchiveManifest) -> ArchiveManifest:
        """Reads every activity file once. The diagnostics count, by reason, all that will not be imported.

        Raises plain ``AdapterError`` when the folder itself is missing: that says nothing about the export.
        """
        if not Path(manifest.root).is_dir():
            raise AdapterError("The folder of the unpacked export cannot be read.")
        files: list[str] = []
        found: Counter = Counter()
        seen: set[str] = set()
        for entry in sorted(set(manifest.entries)):
            try:
                items = self._activity(manifest.root, entry)
            except _Refused as exc:
                found[str(exc)] += 1
                continue
            if sum(1 for _ in _records(items, seen, found)):
                files.append(entry)
            else:
                found["file_without_prompts"] += 1
        diagnostics = tuple(f"{count} {reason}" for reason, count in sorted(found.items()) if count)
        if not files:
            hint = " Export it again as JSON instead of HTML." if found["html_activity_file"] else ""
            raise UnsupportedFormat(
                f"No Gemini Apps prompts in JSON that can be imported.{hint} "
                f"Found: {', '.join(diagnostics) or 'no files'}."
            )
        return replace(
            manifest,
            provider=self.provider,
            detected_files={f"activity_{n}": entry for n, entry in enumerate(files, 1)},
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
        # Sorted here too: a stored manifest may come back with its keys in another order.
        for entry in sorted(set(manifest.detected_files.values())):
            try:
                items = self._activity(manifest.root, entry)
            except _Refused as exc:
                raise AdapterError(f"A detected file can no longer be used: {exc}.") from None
            for record in _records(items, seen, Counter()):
                if position == max(done.position, 0) and last_id != done.last_record_id:
                    raise AdapterError("The checkpoint does not match this export.")
                position, last_id = position + 1, record.record_id
                if position > done.position:
                    yield record, Checkpoint(last_id, position)
        if position < done.position or (position == done.position and last_id != done.last_record_id):
            raise AdapterError("The checkpoint does not match this export.")

    def _activity(self, root: str, entry: str) -> list:
        """The items of a JSON activity file. Raises ``_Refused`` for every other file."""
        if not _is_safe(entry):
            raise _Refused("unsafe_path")
        if _in_drive(entry):
            raise _Refused("unrelated_file")
        other = "other_gemini_file" if _GEMINI.search(entry) else "unrelated_file"
        name = entry.lower()
        if not name.endswith((".json", ".html", ".htm")):
            raise _Refused(other)
        try:
            base = Path(root).resolve(strict=True)
            path = (base / entry).resolve(strict=True)
            if not path.is_relative_to(base):
                raise _Refused("unsafe_path")
            with path.open("rb") as file:
                start = file.read(PEEK_BYTES)
                if name.endswith(".json") and not _ACTIVITY_START.match(start):
                    raise _Refused(other)
                data = start + file.read(self._max_bytes + 1 - len(start))
        except (OSError, ValueError, RuntimeError):
            raise _Refused("unreadable_file") from None
        if len(data) > self._max_bytes:
            raise _Refused("too_large_file")
        if not name.endswith(".json"):
            titles = b" ".join(match[1] for match in _HTML_PRODUCT.finditer(data)).lower()
            raise _Refused("html_activity_file" if b"gemini" in titles else other)
        try:
            items = json.loads(data.decode("utf-8-sig", errors="replace"))
        except (ValueError, RecursionError):
            raise _Refused("broken_json_file") from None
        return items  # a list: the file starts with "["
