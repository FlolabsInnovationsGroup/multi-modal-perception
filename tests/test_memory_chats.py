"""The ChatGPT and Claude readers (seat M2: S2.2 and S3.2). Invented exports only.

Run from the repository root:
    python -m unittest discover -s tests -p "test_memory_chats.py"
"""

import asyncio
import io
import json
import os
import re
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from memory.extraction.service import ExtractionService
from memory.extraction.types import ExtractionPolicy
from memory.imports.base import AdapterError, ArchiveManifest, Checkpoint, UnsupportedFormat
from memory.imports.chatgpt import ChatGPTAdapter
from memory.imports.claude import ClaudeAdapter
from memory.imports.files import Refused, read_array
from memory.imports.gemini import GeminiAdapter
from memory.imports.pipeline import import_conversations
from memory.settings import MemorySettings
from tests.memory_fakes import FakeExtractionClient, candidate, document

POLICY = ExtractionPolicy(allow_external_extraction=True)
START = "00000000-0000-4000-8000-000000000000"


# --- invented exports -------------------------------------------------------------


def node(key, parent, role=None, text="", *, time=None, **message):
    """One ChatGPT message node. Without a role it is the empty root."""
    content = {"content_type": "text", "parts": [text]}
    held = {"id": f"msg-{key}", "author": {"role": role}, "create_time": time, "content": content, "recipient": "all"} | message
    return {"id": key, "parent": parent, "children": [], "message": held if role else None}


def chatgpt(*nodes, conversation_id="c1", current=None, **changes):
    return {"title": "Trip", "create_time": 1.0, "mapping": {item["id"]: item for item in nodes},
            "current_node": current or nodes[-1]["id"], "conversation_id": conversation_id, "id": conversation_id} | changes


def simple(number):
    return chatgpt(node("r", None), node("a", "r", "user", f"question {number}"), node("b", "a", "assistant", f"answer {number}"),
                   conversation_id=f"c{number}")


def said(uuid, sender, text, *, blocks=None, **changes):
    """One Claude message."""
    return {"uuid": uuid, "sender": sender, "text": text, "created_at": "2026-05-01T10:00:00.000000Z",
            "content": [{"type": "text", "text": text}] if blocks is None else blocks, "attachments": [], "files": []} | changes


def claude(*messages, uuid="k1", **changes):
    return {"uuid": uuid, "name": "Trip", "created_at": "2026-05-01T10:00:00Z", "account": {"uuid": "acc"}, "chat_messages": list(messages)} | changes


class ReaderTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)

    def write(self, content, name="conversations.json"):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content if isinstance(content, bytes) else json.dumps(content).encode())

    def manifest(self, **changes):
        entries = tuple(path.relative_to(self.root).as_posix() for path in self.root.rglob("*") if path.is_file())
        return ArchiveManifest(**{"provider": "", "root": str(self.root), "entries": entries, "detected_files": {}, "diagnostics": ()} | changes)

    def read(self, adapter, *conversations, checkpoint=None):
        if conversations:
            self.write(list(conversations))
        checked = adapter.validate(self.manifest())
        return checked, [record for record, _ in adapter.enumerate_records(checked, checkpoint)]

    def one(self, adapter, conversation):
        checked, [record] = self.read(adapter, conversation)
        return record, dict(reversed(line.split(" ")) for line in checked.diagnostics)

    def peek(self, path, size):
        with (self.root / path).open("rb") as file:
            return file.read(size)


class ChatGPTTests(ReaderTests):
    adapter = ChatGPTAdapter(MemorySettings())

    def test_a_simple_chat(self):
        record, found = self.one(self.adapter, chatgpt(
            node("r", None), node("a", "r", "user", " I live in Oslo. ", time=1_767_225_600.5), node("b", "a", "assistant", "Noted."),
            node("c", "b", "user", "And I ski.")))
        self.assertEqual((record.record_id, record.provider, record.title), ("c1", "chatgpt", "Trip"))
        self.assertEqual([(m.message_id, m.role, m.text, m.parent_id) for m in record.messages], [
            ("msg-a", "user", "I live in Oslo.", None), ("msg-b", "assistant", "Noted.", "msg-a"), ("msg-c", "user", "And I ski.", "msg-b")])
        self.assertEqual(record.messages[0].timestamp.isoformat(), "2026-01-01T00:00:00.500000+00:00")
        self.assertEqual((record.messages[1].timestamp, found), (None, {}))

    def test_the_order_comes_from_the_tree_and_not_from_the_file(self):
        nodes = [node("r", None), node("a", "r", "user", "1", time=9), node("b", "a", "assistant", "2", time=5), node("c", "b", "user", "3", time=1)]
        record, _ = self.one(self.adapter, chatgpt(*reversed(nodes), current="c"))
        self.assertEqual([m.text for m in record.messages], ["1", "2", "3"])

    def test_only_the_version_the_user_sees(self):
        """Edited prompts and other answers are left out and counted (Ahsan, 2026-12-30)."""
        nodes = [node("r", None), node("a", "r", "user", "I live in Rome", time=1), node("b", "a", "assistant", "Nice", time=2),
                 node("a2", "r", "user", "I live in Oslo", time=3), node("b2", "a2", "assistant", "Cold", time=4)]
        record, found = self.one(self.adapter, chatgpt(*nodes, current="b2"))
        self.assertEqual([m.text for m in record.messages], ["I live in Oslo", "Cold"])
        self.assertEqual(found, {"message_in_other_version": "2"})
        record, _ = self.one(self.adapter, chatgpt(*nodes, current="b"))  # the user went back to the first version
        self.assertEqual([m.text for m in record.messages], ["I live in Rome", "Nice"])
        for current in (None, "missing", 5, ["a"]):  # nothing says which one: the newest
            record, _ = self.one(self.adapter, chatgpt(*nodes) | {"current_node": current})
            self.assertEqual([m.text for m in record.messages], ["I live in Oslo", "Cold"], current)

    def test_what_is_not_text_is_counted(self):
        picture = {"content_type": "image_asset_pointer", "asset_pointer": "file-service://x"}
        voice = {"content_type": "audio_transcription", "text": "spoken words"}
        record, found = self.one(self.adapter, chatgpt(
            node("r", None), node("s", "r", "system", "hidden", metadata={"is_visually_hidden_from_conversation": True}),
            node("a", "s", "user", content={"content_type": "multimodal_text", "parts": [picture, voice, "look"]}),
            node("t", "a", "assistant", "search(...)", recipient="browser"),
            node("u", "t", "tool", content={"content_type": "execution_output", "text": "42"}),
            node("v", "u", "assistant", content={"content_type": "thoughts", "thoughts": []}),
            node("w", "v", "assistant", ""), node("x", "w", "assistant", "done"), node("y", "x", "critic", "odd role")))
        self.assertEqual([(m.role, m.text) for m in record.messages], [("user", "spoken words\n\nlook"), ("assistant", "done"), ("unknown", "odd role")])
        self.assertEqual(found, {"hidden_message": "1", "attachment_not_imported": "1", "other_content": "3"})

    def test_newer_exports(self):
        """Without children and recipient, with text objects, other times and marks for sources."""
        parts = [{"content_type": "text", "text": "from an object"}, {"content_type": "text"}, "plain"]
        chat = chatgpt(
            node("a", None, "user", content={"content_type": "text", "parts": parts}, time="2026-05-01T10:00:00Z"),
            node("p", "a", "assistant", "let me look", metadata={"is_thinking_preamble_message": True}),
            node("q", "p", "assistant", "hm", channel="analysis"),
            node("b", "q", "assistant", "Oslo\ue200cite\ue202turn0search3\ue201 is cold", time=1_767_225_600_500, channel="final"))
        for item in chat["mapping"].values():
            del item["children"], item["message"]["recipient"]
        record, found = self.one(self.adapter, chat)
        self.assertEqual([m.text for m in record.messages], ["from an object\n\nplain", "Oslo is cold"])
        self.assertEqual([m.timestamp.isoformat() for m in record.messages], ["2026-05-01T10:00:00+00:00", "2026-01-01T00:00:00.500000+00:00"])
        self.assertEqual(found, {"attachment_not_imported": "1", "other_content": "2"})

    def test_missing_and_broken_fields(self):
        broken = chatgpt(
            node("r", None), node("a", "r", "user", "kept", time="yesterday"), node("b", "a", "user", "x", content=None),
            node("c", "b", "user", "x", content={"content_type": "text", "parts": "no list"}), node("d", "c", "user", "x", time=float("inf")),
            node("e", "d", "user", "half \ud83d emoji and \x00"), node("f", "e", "user", "x", author=None), title=None)
        broken["mapping"]["g"] = "not a node"
        record, found = self.one(self.adapter, broken | {"current_node": "f"})
        self.assertEqual([m.text for m in record.messages], ["kept", "x", "half \ufffd emoji and \ufffd", "x"])
        self.assertEqual(([m.timestamp for m in record.messages], record.title, record.messages[3].role), ([None] * 4, "", "unknown"))
        self.assertEqual(found, {"malformed_message": "3", "unreadable_time": "2"})

    def test_a_repeated_message_id_is_counted(self):
        record, found = self.one(self.adapter, chatgpt(node("a", None, "user", "one"), node("b", "a", "user", "two", id="msg-a")))
        self.assertEqual(([m.text for m in record.messages], found), (["one"], {"malformed_message": "1"}))

    def test_the_newest_version_with_iso_times(self):
        nodes = [node("a2", None, "user", "I live in Oslo", time="2026-05-02T10:00:00Z"), node("a", None, "user", "I live in Rome", time="2026-05-01T10:00:00Z")]
        record, _ = self.one(self.adapter, chatgpt(*nodes) | {"current_node": None})
        self.assertEqual([m.text for m in record.messages], ["I live in Oslo"])

    def test_a_circle_and_a_missing_start_end_the_chat(self):
        circle = chatgpt(node("a", "b", "user", "1"), node("b", "a", "assistant", "2"))
        self.assertEqual(len(self.one(self.adapter, circle)[0].messages), 2)
        torn = chatgpt(node("b", "gone", "assistant", "2"), node("c", "b", "user", "3"))
        record, found = self.one(self.adapter, torn)
        self.assertEqual(([m.text for m in record.messages], found), (["2", "3"], {"conversation_without_its_start": "1"}))


class ClaudeTests(ReaderTests):
    adapter = ClaudeAdapter(MemorySettings())

    def test_a_simple_chat(self):
        record, found = self.one(self.adapter, claude(said("m1", "human", "I live in Oslo."), said("m2", "assistant", "Noted.")))
        self.assertEqual((record.record_id, record.provider, record.title), ("k1", "claude", "Trip"))
        self.assertEqual([(m.message_id, m.role, m.text, m.parent_id) for m in record.messages],
                         [("m1", "user", "I live in Oslo.", None), ("m2", "assistant", "Noted.", "m1")])
        self.assertEqual((record.messages[0].timestamp.isoformat(), found), ("2026-05-01T10:00:00+00:00", {}))

    def test_an_older_export_without_blocks(self):
        old = [{"uuid": "m1", "sender": "human", "text": "plain", "created_at": "2024-05-01T10:00:00Z"}, said("m2", "assistant", "text", blocks=[])]
        self.assertEqual([m.text for m in self.one(self.adapter, claude(*old))[0].messages], ["plain", "text"])

    def test_only_the_version_the_user_saw_last(self):
        messages = [said("m1", "human", "I live in Rome", parent_message_uuid=START), said("m2", "assistant", "Nice", parent_message_uuid="m1"),
                    said("m3", "human", "I live in Oslo", parent_message_uuid=START), said("m4", "assistant", "Cold", parent_message_uuid="m3")]
        record, found = self.one(self.adapter, claude(*messages))
        self.assertEqual(([m.text for m in record.messages], found), (["I live in Oslo", "Cold"], {"message_in_other_version": "2"}))

    def test_the_version_the_export_names_and_a_start_without_a_parent(self):
        for start in (None, START):
            messages = [said("m1", "human", "I live in Rome", parent_message_uuid=start), said("m2", "assistant", "Nice", parent_message_uuid="m1"),
                        said("m3", "human", "I live in Oslo", parent_message_uuid=start), said("m4", "assistant", "Cold", parent_message_uuid="m3")]
            for current, expected in ((None, "Oslo"), ("gone", "Oslo"), (["m2"], "Oslo"), ("m4", "Oslo"), ("m2", "Rome")):
                record, found = self.one(self.adapter, claude(*messages, current_leaf_message_uuid=current))
                self.assertEqual((record.messages[0].text, len(record.messages), found), (f"I live in {expected}", 2, {"message_in_other_version": "2"}))
        messages = [said(f"m{n}", "human", str(n), parent_message_uuid=None) for n in range(3)]  # no parents at all
        self.assertEqual(len(self.one(self.adapter, claude(*messages))[0].messages), 3)

    def test_the_named_version_counts_although_another_message_is_damaged(self):
        for damage in ({"uuid": 5}, {"parent_message_uuid": "gone"}, {"parent_message_uuid": 7}):
            messages = [said("m1", "human", "I live in Rome", parent_message_uuid=START), said("m2", "assistant", "Nice", parent_message_uuid="m1") | damage,
                        said("m3", "human", "I live in Oslo", parent_message_uuid=START), said("m4", "assistant", "Cold", parent_message_uuid="m3")]
            record, _ = self.one(self.adapter, claude(*messages, current_leaf_message_uuid="m4"))
            self.assertEqual([m.text for m in record.messages], ["I live in Oslo", "Cold"], damage)
        # The named version does not lead back to the start: then nothing is left out.
        torn = [said("m1", "human", "1", parent_message_uuid=START), said("m2", "human", "2", parent_message_uuid="gone"), said("m3", "human", "3", parent_message_uuid="m2")]
        flat = [said(f"m{n}", "human", str(n), parent_message_uuid=None) for n in (1, 2, 3)]
        for messages in (torn, flat):
            self.assertEqual(len(self.one(self.adapter, claude(*messages, current_leaf_message_uuid="m3"))[0].messages), 3)

    def test_content_that_is_no_list(self):
        for content in ("I live in Oslo", {"type": "text"}, 5):
            record, found = self.one(self.adapter, claude(said("m1", "human", "I live in Oslo", blocks=content)))
            self.assertEqual(([m.text for m in record.messages], found), (["I live in Oslo"], {}))

    def test_a_placeholder_is_not_the_answer(self):
        real = [{"type": "text", "text": "the real answer"}]
        record, _ = self.one(self.adapter, claude(said("m1", "assistant", "This block is not supported on your device.", blocks=real)))
        self.assertEqual(record.messages[0].text, "the real answer")

    def test_unclear_parents_lose_nothing(self):
        for parents in ((START, "gone", "m2"), (None, "m1", "m2"), (START, 5, "m2")):
            messages = [said(f"m{n}", "human", str(n), parent_message_uuid=parent) for n, parent in enumerate(parents, 1)]
            record, found = self.one(self.adapter, claude(*messages))
            self.assertEqual(([m.text for m in record.messages], found), (["1", "2", "3"], {}), parents)
        messages = [said("m1", "human", "1"), said("m2", "human", "2", parent_message_uuid="m1"), said("m3", "human", "3")]
        self.assertEqual(len(self.one(self.adapter, claude(*messages))[0].messages), 3)  # two do not say where they belong

    def test_what_is_not_text_is_counted(self):
        blocks = [{"type": "thinking", "thinking": "hm"}, {"type": "text", "text": "one"}, {"type": "tool_use", "name": "x"}, {"type": "text", "text": "two"}]
        record, found = self.one(self.adapter, claude(
            said("m1", "human", "see file", attachments=[{"file_name": "a.txt", "extracted_content": "SECRET"}], files=[{"file_name": "b.png"}]),
            said("m2", "assistant", "one two", blocks=blocks), said("m3", "human", " ")))
        self.assertEqual([m.text for m in record.messages], ["see file", "one\n\ntwo"])
        self.assertEqual(found, {"attachment_not_imported": "2", "other_content": "2"})

    def test_missing_and_broken_fields(self):
        record, found = self.one(self.adapter, claude(
            said("m1", "human", "kept", created_at="noon"), said("", "human", "x"), "text", said("m2", None, "who"), said("m2", "human", "again"),
            said("m3", ["human"], "x", created_at=None), {"uuid": "m4", "sender": "human"}, name=7))
        self.assertEqual([(m.role, m.text) for m in record.messages], [("user", "kept"), ("unknown", "who"), ("unknown", "x")])
        self.assertEqual((found, record.title), ({"malformed_message": "4", "unreadable_time": "1"}, ""))


class BothTests(ReaderTests):
    """What holds for every conversations.json, whoever wrote it."""

    cases = ((ChatGPTAdapter(MemorySettings()), simple), (ClaudeAdapter(MemorySettings()), lambda n: claude(said(f"m{n}", "human", f"question {n}"), uuid=f"c{n}")))

    def each(self):
        for adapter, make in self.cases:
            with self.subTest(provider=adapter.provider):
                for path in sorted(self.root.rglob("*"), reverse=True):
                    path.rmdir() if path.is_dir() else path.unlink()
                yield adapter, make

    def test_each_adapter_knows_only_its_own_files(self):
        everybody = [adapter for adapter, _ in self.cases] + [GeminiAdapter(MemorySettings())]
        for adapter, make in self.each():
            self.write([make(1)], "export/conversations.json")
            entries = self.manifest().entries
            self.assertEqual([other.provider for other in everybody if other.detect(entries, self.peek)], [adapter.provider])
            for other, _ in self.cases:
                if other is not adapter:
                    with self.assertRaisesRegex(UnsupportedFormat, "1 not_a_conversation"):
                        other.validate(self.manifest())

    def test_a_title_cannot_disguise_an_export(self):
        for adapter, make in self.each():
            self.write([make(1) | {"title": '"mapping": {', "name": '"chat_messages": ['}])
            self.assertEqual([other.provider for other, _ in self.cases if other.detect(self.manifest().entries, self.peek)], [adapter.provider])

    def test_detect_reads_only_the_start_and_survives_odd_entries(self):
        sizes = []

        def peek(path, size):
            sizes.append(size)
            raise OSError

        for adapter, _ in self.cases:
            self.assertFalse(adapter.detect(["conversations.json", "../conversations.json", "C:/conversations.json", "a.json", ""], peek))
        self.assertEqual(sizes, [65536, 65536])

    def test_numbered_parts_are_read_in_their_order(self):
        for adapter, make in self.each():
            for number in (10, 2, 1):
                self.write([make(number)], f"conversations-{number:03d}.json" if number != 10 else "conversations-10.json")
            self.write({"user": "x"}, "user.json")
            checked, records = self.read(adapter)
            self.assertEqual([record.record_id for record in records], ["c1", "c2", "c10"])
            self.assertEqual((checked.diagnostics, checked.provider), (("7 missing_part", "1 other_file"), adapter.provider))

    def test_the_same_chat_twice_counts_once(self):
        for adapter, make in self.each():
            self.write([make(1), make(2), make(1)], "conversations-1.json")
            self.write([make(2), make(3)], "conversations-2.json")
            checked, records = self.read(adapter)
            self.assertEqual(([record.record_id for record in records], checked.diagnostics), (["c1", "c2", "c3"], ("2 repeated_conversation",)))

    def test_one_bad_conversation_does_not_stop_the_others(self):
        for adapter, make in self.each():
            bad = make(5)
            for key in ("id", "conversation_id", "uuid"):
                bad.pop(key, None)
            empty = make(6) | {adapter.marker: {} if adapter.provider == "chatgpt" else []}
            wrong = make(7) | {adapter.marker: "text"}
            checked, records = self.read(adapter, bad, make(1), 5, None, {"x": 1}, empty, wrong, make(8) | ({"conversation_id": "x" * 256} if adapter.provider == "chatgpt" else {"uuid": "x" * 256}))
            self.assertEqual([record.record_id for record in records], ["c1"])
            self.assertEqual(checked.diagnostics, ("1 conversation_without_text", "3 malformed_conversation", "3 not_a_conversation"))

    def test_broken_files_say_why(self):
        for adapter, make in self.each():
            good = json.dumps([make(1), make(2)]).encode()
            for content, reason in ((good[:-20], "broken_json_file"), (good + b"x", "broken_json_file"), (good.replace(b"}, {", b"} ; {"), "broken_json_file"), (good[:-1] + b",]", "broken_json_file"),
                                    (json.dumps(make(1)).encode(), "not_a_list"), (b"", "not_a_list"), (b"\x00\xff", "not_a_list"),
                                    (b"[]", "file_without_conversations"), (b"[" * 100_000, "broken_json_file"), (b"[1 2]", "broken_json_file")):
                self.write(content)
                with self.assertRaises(UnsupportedFormat) as caught:
                    adapter.validate(self.manifest())
                self.assertIn(f"1 {reason}", str(caught.exception))
                self.assertNotIn("question", str(caught.exception))
            self.write(b"\xef\xbb\xbf" + good)  # a byte order mark is fine
            self.assertEqual(len(self.read(adapter)[1]), 2)

    def test_a_broken_part_does_not_stop_the_other_parts(self):
        for adapter, make in self.each():
            self.write(json.dumps([make(1), make(2)]).encode()[:-5], "conversations-1.json")
            self.write([make(2), make(3)], "conversations-2.json")
            checked, records = self.read(adapter)
            self.assertEqual(([record.record_id for record in records], checked.diagnostics), (["c2", "c3"], ("1 broken_json_file",)))

    def test_a_conversation_that_is_too_large_is_not_read(self):
        for adapter, make in self.each():
            small = type(adapter)(MemorySettings(import_max_file_mb=1))
            self.write([make(1) | {"padding": "x" * 3_000_000}])
            with self.assertRaisesRegex(UnsupportedFormat, "1 too_large_conversation"):
                small.validate(self.manifest())
            self.write([make(number) | {"padding": "x" * 300_000} for number in range(8)])  # the file may be larger than one chat
            self.assertEqual(len(self.read(small)[1]), 8)

    def test_small_text_that_would_fill_the_memory_is_not_read(self):
        from memory.imports import files, gemini

        with mock.patch.object(files, "MAX_JSON_PARTS", 100_000), mock.patch.object(gemini, "MAX_JSON_PARTS", 100_000):
            for adapter, make in self.each():
                self.write([make(1) | {"padding": [[] for _ in range(100_000)]}])
                with self.assertRaisesRegex(UnsupportedFormat, "1 too_large_conversation"):
                    adapter.validate(self.manifest())
            self.write([{"header": "Gemini Apps", "padding": [[] for _ in range(100_000)]}], "Gemini Apps/MyActivity.json")
            with self.assertRaisesRegex(UnsupportedFormat, "1 too_large_file"):
                GeminiAdapter(MemorySettings()).validate(self.manifest())

    def test_the_dates_and_the_file_of_a_chat(self):
        for adapter, make in self.each():
            keys = ("create_time", "update_time") if adapter.provider == "chatgpt" else ("created_at", "updated_at")
            self.write([make(1) | dict(zip(keys, ("2026-05-01T10:00:00Z", "yesterday")))], "export/conversations.json")
            checked, [record] = self.read(adapter)
            self.assertEqual((record.created_at.isoformat(), record.updated_at, record.source_path), ("2026-05-01T10:00:00+00:00", None, "export/conversations.json"))
            self.assertEqual(checked.diagnostics, ("1 unreadable_time",))

    def test_an_import_goes_on_where_it_stopped(self):
        for adapter, make in self.each():
            self.write([make(number) for number in range(4)], "conversations-1.json")
            self.write([make(number) for number in range(4, 7)], "conversations-2.json")
            checked = adapter.validate(self.manifest())
            steps = list(adapter.enumerate_records(checked))
            self.assertEqual([record.record_id for record, _ in steps], [f"c{number}" for number in range(7)])
            for position, (_, checkpoint) in enumerate(steps, 1):
                self.assertEqual(checkpoint, Checkpoint(f"c{position - 1}", position))
                rest = [record.record_id for record, _ in adapter.enumerate_records(checked, checkpoint)]
                self.assertEqual(rest, [f"c{number}" for number in range(position, 7)])
            for wrong in (Checkpoint("other", 2), Checkpoint("c6", 8), Checkpoint("other", 7), Checkpoint(None, 3)):
                with self.assertRaises(AdapterError):
                    list(adapter.enumerate_records(checked, wrong))
            (self.root / "conversations-2.json").write_text("[", encoding="utf-8")
            with self.assertRaises(AdapterError):
                list(adapter.enumerate_records(checked))

    def test_paths_that_lead_outside_are_refused(self):
        for adapter, make in self.each():
            (self.root / "in").mkdir()
            (self.root / "conversations.json").write_text(json.dumps([make(1)]), encoding="utf-8")
            entries = ["../conversations.json", "/conversations.json", "a/../../conversations.json", "..\\conversations.json"]
            link = self.root / "in" / "linked"  # a folder inside the export that is really the one around it
            if os.name == "nt":
                import _winapi

                _winapi.CreateJunction(str(self.root), str(link))  # needs no special right, unlike a symbolic link
            else:
                os.symlink(self.root, link)
            entries.append("linked/conversations.json")
            with self.assertRaises(UnsupportedFormat) as caught:
                adapter.validate(self.manifest(root=str(self.root / "in"), entries=tuple(entries)))
            # The one with a backslash has no known file name, so it is not even opened.
            self.assertIn(f"{len(entries) - 1} unsafe_path", str(caught.exception))
            link.rmdir() if os.name == "nt" else link.unlink()

    def test_a_missing_folder_or_manifest_is_not_a_bad_export(self):
        for adapter, _ in self.each():
            with self.assertRaises(AdapterError) as caught:
                adapter.validate(self.manifest(root=str(self.root / "gone")))
            self.assertNotIsInstance(caught.exception, UnsupportedFormat)
            with self.assertRaises(AdapterError):
                list(adapter.enumerate_records(self.manifest()))

    def test_from_the_file_to_a_candidate(self):
        """M2 reads the export, M4 filters it and finds the memories."""
        for adapter, make in self.each():
            self.write([make(1), make(2), make(3)])
            checked = adapter.validate(self.manifest())
            records = [record for record, _ in adapter.enumerate_records(checked)]
            client = FakeExtractionClient(lambda user: document(user, candidate(re.search(r"question \d", user)[0])))

            async def collect():
                service = ExtractionService(client, MemorySettings())
                return [item async for item in import_conversations(records, POLICY, service, excluded=["c2"])]

            *pieces, summary = asyncio.run(collect())
            found = [draft for piece in pieces for draft in piece.outcome.drafts]
            self.assertEqual([(draft.value, draft.claim_type) for draft in found], [("question 1", "explicit"), ("question 3", "explicit")])
            [evidence] = found[0].evidence
            self.assertEqual((evidence.provider, evidence.conversation_id, evidence.message_id), (adapter.provider, "c1", records[0].messages[0].message_id))
            self.assertEqual((summary.conversations_seen, summary.conversations_skipped), (3, {"excluded_by_user": 1}))

    def test_capabilities_say_beta(self):
        for adapter, _ in self.cases:
            found = adapter.capabilities()
            self.assertEqual((found.provider, found.adapter_version), (adapter.provider, "0.1.0"))
            self.assertIn("Beta", found.limitations[0])


class ArrayTests(unittest.TestCase):
    def test_items_across_every_block_border(self):
        items = [{"a": "x" * 5, "b": [1, 2.5, None]}, 17, "\u00e4\\\"]", [], {}, -3]
        text = json.dumps(items, indent=1)
        from memory.imports import files

        block = files._BLOCK
        self.addCleanup(setattr, files, "_BLOCK", block)
        for size in range(1, 40):
            files._BLOCK = size
            self.assertEqual(list(read_array(io.StringIO(text), 1000)), items, size)
            with self.assertRaises(Refused):
                list(read_array(io.StringIO(text[:-1]), 1000))

    def test_time_and_memory_grow_with_the_length(self):
        text = "[" + ",".join('{"mapping": "%s"}' % ("x" * 2000) for _ in range(10_000)) + "]"  # 20 MB
        start = time.perf_counter()
        self.assertEqual(sum(1 for _ in read_array(io.StringIO(text), 10**7)), 10_000)
        self.assertLess(time.perf_counter() - start, 5)
        for hostile in ("[" + " " * 5_000_000, '["' + "\\" * 5_000_001, "[" + "1" * 3_000_000, "[" + '{"a":' * 500_000, "[,,"):
            start = time.perf_counter()
            with self.assertRaises(Refused):
                list(read_array(io.StringIO(hostile), 10**7))
            self.assertLess(time.perf_counter() - start, 5, hostile[:6])


if __name__ == "__main__":
    unittest.main()
