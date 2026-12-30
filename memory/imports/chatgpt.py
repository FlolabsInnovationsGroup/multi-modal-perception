"""ChatGPT data export, ``conversations.json`` (memory pack S2.2). Beta.

OpenAI does not document the file. What is read here is the layout that public open-source importers
agree on; it has not been checked against a real export:

- a list of conversations, each with ``mapping``: message nodes that point to their ``parent``;
- editing a prompt or asking again makes a second branch. ``current_node`` is the end of the one
  the user sees. Only that one is imported; the messages of the others are counted.
"""

from __future__ import annotations

from collections import Counter
from datetime import datetime, timedelta, timezone
from typing import Any

from memory.extraction.types import NormalizedMessage
from memory.imports.base import Capabilities
from memory.imports.conversations import ConversationsAdapter, path_to_root, text_id
from memory.imports.files import clean

_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
_ROLES = ("user", "assistant", "system", "tool")


def _time(value: object) -> datetime | None:
    """Seconds since 1970. Raises ``ValueError`` or ``OverflowError`` for anything else."""
    if value is None:
        return None
    if type(value) not in (int, float):
        raise ValueError("not a time")
    return _EPOCH + timedelta(seconds=value)


def _text(content: object, found: Counter) -> str:
    """What was typed, said or answered. Pictures, files, tool calls and hidden reasoning are only counted."""
    if not isinstance(content, dict):
        raise ValueError("no content")
    parts = content.get("parts")
    if content.get("content_type") not in ("text", "multimodal_text"):
        found["other_content"] += 1
        return ""
    if not isinstance(parts, list):
        raise ValueError("no parts")
    texts = []
    for part in parts:
        if isinstance(part, dict) and part.get("content_type") == "audio_transcription":
            part = part.get("text")
        if isinstance(part, str):
            texts.append(clean(part))
        else:
            found["attachment_not_imported"] += 1
    return "\n\n".join(filter(None, texts))


class ChatGPTAdapter(ConversationsAdapter):
    provider = "chatgpt"
    version = "0.1.0"
    marker = "mapping"

    def capabilities(self) -> Capabilities:
        return Capabilities(
            provider=self.provider,
            adapter_version=self.version,
            formats=("zip", "json"),
            methods=("archive_upload",),
            limitations=(
                "Beta: the format is not documented by OpenAI and was not checked against a real export.",
                "Only conversations.json and its numbered parts. chat.html is not read.",
                "Only the version of a chat that the user sees; edited prompts and other answers are counted.",
                "Pictures, files, tool results and custom instructions are not imported.",
            ),
            required_configuration=(),
        )

    def _conversation(self, item: dict[str, Any], found: Counter) -> tuple[str, str, list[NormalizedMessage]]:
        record_id = text_id(item.get("conversation_id") or item.get("id"))
        nodes = item["mapping"]
        if not isinstance(nodes, dict):
            raise ValueError("no messages")
        nodes = {key: node for key, node in nodes.items() if isinstance(node, dict)}
        found["malformed_message"] += len(item["mapping"]) - len(nodes)
        parents = {key: node.get("parent") if isinstance(node.get("parent"), str) else None for key, node in nodes.items()}
        shown = path_to_root(parents, self._end(item.get("current_node"), nodes, parents))
        if shown and parents[shown[0]] is not None:
            found["conversation_without_its_start"] += 1

        messages: list[NormalizedMessage] = []
        ids: set[str] = set()
        for key in shown:
            try:
                message = self._message(key, nodes[key], messages[-1].message_id if messages else None, found)
            except ValueError:
                found["malformed_message"] += 1
                continue
            if message and message.message_id not in ids:
                ids.add(message.message_id)
                messages.append(message)
        hidden = set(nodes) - set(shown)
        found["message_in_other_version"] += sum(isinstance(nodes[key].get("message"), dict) for key in hidden)
        title = item.get("title")
        return record_id, clean(title) if isinstance(title, str) else "", messages

    @staticmethod
    def _end(current: object, nodes: dict[str, dict], parents: dict[str, str | None]) -> str:
        """The last message the user sees. Without it, the newest one that nothing follows."""
        if isinstance(current, str) and current in nodes:
            return current
        followed = set(parents.values())
        ends = [key for key in nodes if key not in followed] or list(nodes)

        def written(key: str) -> float:
            message = nodes[key].get("message")
            time = message.get("create_time") if isinstance(message, dict) else None
            return time if type(time) in (int, float) and time == time else float("-inf")

        return max(reversed(ends), key=written, default="")

    @staticmethod
    def _message(key: str, node: dict, parent: str | None, found: Counter) -> NormalizedMessage | None:
        """``None`` when there is nothing to import. Raises ``ValueError`` when it cannot be read."""
        message = node.get("message")
        if message is None:  # the root of the tree
            return None
        if not isinstance(message, dict):
            raise ValueError("not a message")
        author, metadata = message.get("author"), message.get("metadata")
        role = author.get("role") if isinstance(author, dict) else None
        if isinstance(metadata, dict) and metadata.get("is_visually_hidden_from_conversation"):
            found["hidden_message"] += 1
            return None
        if message.get("recipient") not in (None, "all"):  # the assistant talking to a tool
            found["other_content"] += 1
            return None
        text = _text(message.get("content"), found)
        if not text:
            return None
        try:
            time = _time(message.get("create_time"))
        except (ValueError, OverflowError):
            found["unreadable_time"] += 1
            time = None
        return NormalizedMessage(text_id(message.get("id") or key), role if role in _ROLES else "unknown", text, time, parent)
