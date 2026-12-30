"""Claude data export, ``conversations.json`` (memory pack S3.2). Beta.

Anthropic does not document the file. What is read here follows the code of the open-source importers
of Cherry Studio, LibreChat, Unsloth and claude-mem, looked up on 2026-12-30. It has not been checked
against a real export:

- a list of conversations, each with ``uuid``, ``name`` and ``chat_messages``;
- a message has a ``sender`` ("human" or "assistant"), ``content`` blocks and the older plain ``text``;
- ``text`` can hold placeholders where a tool was used, so the blocks come first;
- newer exports name the ``parent_message_uuid``, and some the ``current_leaf_message_uuid``. Then only
  the version the user sees last is imported.
"""

from __future__ import annotations

from collections import Counter
from typing import Any

from memory.extraction.types import NormalizedMessage
from memory.imports.base import Capabilities
from memory.imports.conversations import ConversationsAdapter, path_to_root, text_id
from memory.imports.files import clean, iso_time

_ROLES = {"human": "user", "assistant": "assistant"}


def _text(message: dict, found: Counter) -> str:
    """The text blocks. Reasoning, tool calls and files are only counted."""
    blocks = message.get("content")
    texts = []
    for block in blocks if isinstance(blocks, list) else ():
        if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str):
            texts.append(clean(block["text"]))
        else:
            found["other_content"] += 1
    for name in ("attachments", "files"):
        if isinstance(message.get(name), list):
            found["attachment_not_imported"] += len(message[name])
    if not isinstance(blocks, list) or not blocks:  # older exports
        plain = message.get("text")
        if not isinstance(plain, str):
            raise ValueError("no text")
        texts.append(clean(plain))
    return "\n\n".join(filter(None, texts))


def _shown(items: list[dict], current: object) -> list[dict]:
    """The messages of the version that ends with ``current``, else with the last message in the file.

    All of them when the parents do not form one tree: then nothing says which belong together.
    """
    by_id = {item.get("uuid"): item for item in items if isinstance(item.get("uuid"), str)}
    links = {key: parent if isinstance(parent := item.get("parent_message_uuid"), str) else None for key, item in by_id.items()}
    if isinstance(current, str) and current in by_id and any(links.values()):
        # The named version counts even when another message is damaged, as long as it goes back to the start.
        path = path_to_root(links, current)
        start = by_id[path[0]].get("parent_message_uuid", 0)
        if start == items[0].get("parent_message_uuid", 0) and (start is None or isinstance(start, str) and start not in by_id):
            return [by_id[key] for key in path]
    parents = {key: item.get("parent_message_uuid", 0) for key, item in by_id.items()}
    if len(by_id) != len(items) or not all(parent is None or isinstance(parent, str) for parent in parents.values()):
        return items
    # The start has no parent, or one made-up id that all first messages share. No parents at all is an old export.
    if len({parent for parent in parents.values() if parent not in by_id}) != 1 or not any(parents.values()):
        return items
    return [by_id[key] for key in path_to_root(parents, items[-1]["uuid"])]


class ClaudeAdapter(ConversationsAdapter):
    provider = "claude"
    version = "0.1.0"
    marker = "chat_messages"
    title_key = "name"
    time_keys = ("created_at", "updated_at")
    read_time = staticmethod(iso_time)

    def capabilities(self) -> Capabilities:
        return Capabilities(
            provider=self.provider,
            adapter_version=self.version,
            formats=("zip", "json"),
            methods=("archive_upload",),
            limitations=(
                "Beta: the format is not documented by Anthropic and was not checked against a real export.",
                "Only conversations.json and its numbered parts. Projects and Claude's own memory are not read.",
                "Only the version of a chat that the user saw last, when the export says which that is.",
                "Attached files, reasoning and tool results are not imported.",
            ),
            required_configuration=(),
        )

    def _conversation(self, item: dict[str, Any], found: Counter) -> tuple[str, list[NormalizedMessage]]:
        record_id = text_id(item.get("uuid"))
        if not isinstance(item["chat_messages"], list):
            raise ValueError("no messages")
        items = [message for message in item["chat_messages"] if isinstance(message, dict)]
        found["malformed_message"] += len(item["chat_messages"]) - len(items)
        shown = _shown(items, item.get("current_leaf_message_uuid")) if items else []
        found["message_in_other_version"] += len(items) - len(shown)

        messages: list[NormalizedMessage] = []
        ids: set[str] = set()
        for message in shown:
            try:
                message_id, text = text_id(message.get("uuid")), _text(message, found)
                if message_id in ids:
                    raise ValueError("repeated id")
            except ValueError:
                found["malformed_message"] += 1
                continue
            if not text:
                continue
            time = self._moment(message.get("created_at"), found)
            ids.add(message_id)
            role = _ROLES.get(message.get("sender"), "unknown") if isinstance(message.get("sender"), str) else "unknown"
            messages.append(NormalizedMessage(message_id, role, text, time, messages[-1].message_id if messages else None))
        return record_id, messages
