"""The Gemini export reader (memory pack S3.3), offline. Every export here is invented.

Run from the repository root:
    python -m unittest discover -s tests -p "test_memory_gemini.py"
"""

import json
import os
import sys
import tempfile
import time
import tracemalloc
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

from memory.imports.base import AdapterError, ArchiveManifest, BaseMemoryAdapter, Checkpoint, UnsupportedFormat
from memory.imports.gemini import PEEK_BYTES, GeminiAdapter, html_to_text
from memory.settings import MemorySettings

GOLDEN = Path(__file__).parent / "memory_golden" / "gemini"
ACTIVITY = "Takeout/My Activity/Gemini Apps/MyActivity.json"
ADAPTER = GeminiAdapter(MemorySettings())


def manifest(root, entries=None):
    if entries is None:
        entries = [path.relative_to(root).as_posix() for path in Path(root).rglob("*") if path.is_file()]
    return ArchiveManifest("gemini", str(root), tuple(entries), {}, ())


def read(source, checkpoint=None, adapter=ADAPTER):
    """``[(record, checkpoint)]`` of a manifest that is validated first."""
    return list(adapter.enumerate_records(adapter.validate(source), checkpoint))


def texts(pairs):
    return [[message.text for message in record.messages] for record, _ in pairs]


def detects(root):
    asked = []

    def peek(path, n):
        asked.append(n)
        return (Path(root) / path).read_bytes()[:n]

    return ADAPTER.detect(manifest(root).entries, peek), asked


def item(title="Prompted hello", **changes):
    known = {"header": "Gemini Apps", "title": title, "time": "2026-01-01T00:00:00Z", "products": ["Gemini Apps"]}
    return {**known, **changes}


class GoldenExportTests(unittest.TestCase):
    def test_gemini_only_supported_content(self):
        """The adapter only imports supported and validated Gemini-related content."""
        source = manifest(GOLDEN / "english")
        self.assertEqual(texts(read(source)), [
            [
                "Plan a vegetarian dinner, I am allergic to walnuts",
                "Dinner\n\nTry a lentil stew & rice:\n\n- lentils\n- rice\n\nNo walnuts.",
            ],
            ["My sister Rosalind moves to Turin in May"],
            ["A prompt without a time", "Noted."],
        ])
        checked = ADAPTER.validate(source)
        self.assertEqual(checked.detected_files, {"activity_1": ACTIVITY})
        # Everything else is accounted for: Chrome, YouTube and Maps activity, Chrome history, Drive;
        # Gems, saved info and Gemini memory; the "Used ..." event; the Search item in the Gemini file.
        self.assertEqual(set(checked.diagnostics), {
            "3 file_without_prompts", "2 unrelated_file", "3 other_gemini_file",
            "1 not_a_prompt", "4 other_product_item",
        })

    def test_an_export_without_gemini_activity_is_refused(self):
        everything = manifest(GOLDEN / "english").entries
        gems_and_memory = [entry for entry in everything if "Takeout/Gemini/" in entry]
        for entries in ([entry for entry in everything if entry != ACTIVITY], gems_and_memory, []):
            with self.subTest(len(entries)), self.assertRaises(UnsupportedFormat):
                ADAPTER.validate(manifest(GOLDEN / "english", entries))

    def test_roles_times_and_links_between_messages(self):
        (first, _), (second, _), (third, _) = read(manifest(GOLDEN / "english"))
        self.assertEqual(first.provider, "gemini")
        self.assertEqual([message.role for message in first.messages], ["user", "assistant"])
        self.assertEqual(first.messages[0].timestamp, datetime(2026, 3, 2, 18, 4, 5, 123000, timezone.utc))
        self.assertEqual(first.messages[1].parent_id, first.messages[0].message_id)
        self.assertEqual([message.role for message in second.messages], ["user"])
        self.assertIsNone(third.messages[0].timestamp)

    def test_a_translated_export_is_recognised_by_its_content(self):
        root = GOLDEN / "translated"
        [(record, _)] = read(manifest(root))
        self.assertIn("Ich spiele Bratsche in Köln", record.messages[0].text)
        self.assertEqual(record.messages[0].timestamp.utcoffset(), timedelta(hours=2))
        self.assertIn("1 translated_label_kept", ADAPTER.validate(manifest(root)).diagnostics)

    def test_a_translated_folder_name_is_not_needed(self):
        content = next((GOLDEN / "translated").rglob("*.json")).read_bytes()
        with tempfile.TemporaryDirectory() as folder:
            (Path(folder) / "x.json").write_bytes(content)
            self.assertTrue(detects(folder)[0])
            self.assertEqual(len(read(manifest(folder))), 1)

    def test_html_activity_is_named_as_unsupported(self):
        root = GOLDEN / "html"
        self.assertTrue(detects(root)[0])
        with self.assertRaisesRegex(UnsupportedFormat, "JSON instead of HTML.*1 html_activity_file") as caught:
            ADAPTER.validate(manifest(root))
        self.assertNotIn("MyActivity", str(caught.exception))
        self.assertNotIn("UNRELATED", str(caught.exception))

    def test_capabilities_say_beta(self):
        found = ADAPTER.capabilities()
        self.assertIsInstance(ADAPTER, BaseMemoryAdapter)
        self.assertEqual((found.provider, found.adapter_version), (ADAPTER.provider, ADAPTER.version))
        self.assertTrue(found.limitations[0].startswith("Beta"))


class ResumeTests(unittest.TestCase):
    def test_resuming_after_any_record_gives_exactly_the_rest(self):
        source = manifest(GOLDEN / "english")
        full = read(source)
        self.assertEqual([point.position for _, point in full], [1, 2, 3])
        for n, (_, point) in enumerate(full, 1):
            self.assertEqual(read(source, point), full[n:])
        self.assertEqual(read(source, Checkpoint(None, 0)), full)

    def test_ids_are_stable_and_unique(self):
        ids = [[record.record_id for record, _ in read(manifest(GOLDEN / "english"))] for _ in range(2)]
        self.assertEqual(ids[0], ids[1])
        self.assertEqual(len(set(ids[0])), 3)

    def test_a_checkpoint_of_another_export_is_refused(self):
        source = manifest(GOLDEN / "english")
        last = read(source)[-1][1]
        for wrong in (Checkpoint("gemini-other", 1), Checkpoint("gemini-other", 3), Checkpoint(last.last_record_id, 9),
                      Checkpoint(last.last_record_id, 0), Checkpoint(last.last_record_id, -1), Checkpoint(None, 2)):
            with self.subTest(wrong), self.assertRaises(AdapterError):
                read(source, wrong)

    def test_a_manifest_that_was_not_validated_is_refused(self):
        with self.assertRaises(AdapterError):
            list(ADAPTER.enumerate_records(manifest(GOLDEN / "english")))


class BuiltExportTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name) / "root"
        self.root.mkdir()

    def write(self, content, name=ACTIVITY):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content if isinstance(content, bytes) else json.dumps(content).encode())
        return manifest(self.root)

    def diagnostics(self, source=None):
        return set(ADAPTER.validate(source or manifest(self.root)).diagnostics)


class DriveTests(BuiltExportTests):
    def test_a_file_in_drive_is_never_activity(self):
        item = {"header": "Gemini Apps", "products": ["Gemini Apps"], "title": "Prompted SEEDED", "time": "2026-01-01T00:00:00Z"}
        source = self.write([item], "Takeout/Drive/notes/MyActivity.json")
        with self.assertRaisesRegex(UnsupportedFormat, "1 unrelated_file"):
            ADAPTER.validate(source)
        self.assertFalse(ADAPTER.detect(source.entries, lambda entry, n: (self.root / entry).read_bytes()[:n]))


class DetectTests(BuiltExportTests):
    def test_detect_reads_only_a_small_start(self):
        self.write([item()] + [item(f"Prompted {'x' * 200} {n}") for n in range(200)], "a/b.json")
        found, asked = detects(self.root)
        self.assertTrue(found)
        self.assertEqual(asked, [PEEK_BYTES])

    def test_other_exports_are_not_detected(self):
        self.write([{"title": "A chat about Gemini Apps", "mapping": {}}], "conversations.json")
        self.write([{"header": "Chrome", "title": "Gemini Apps", "products": ["Chrome"]}], "Chrome/MyActivity.json")
        self.write(b"<html>Gemini Apps</html>", "chat.html")
        self.assertFalse(detects(self.root)[0])

    def test_detect_never_asks_for_an_unsafe_path_and_survives_a_missing_file(self):
        def peek(path, n):
            self.assertNotIn("..", path)
            raise FileNotFoundError

        self.assertFalse(ADAPTER.detect(["../Gemini Apps/MyActivity.json", "gone.json"], peek))


class HostileInputTests(BuiltExportTests):
    def test_paths_that_leave_the_root_are_refused_everywhere(self):
        outside = self.root.parent / "outside.json"
        outside.write_text(json.dumps([item("Prompted OUTSIDE")]))
        self.write([item()])
        bad = ("../outside.json", "a/../../outside.json", outside.as_posix(), "/outside.json", "..\\outside.json",
               "C:outside.json", "./" + ACTIVITY, "", "a//b.json", "x\x00.json")
        source = manifest(self.root, (ACTIVITY, *bad))
        self.assertEqual(texts(read(source)), [["hello"]])
        self.assertEqual(self.diagnostics(source), {f"{len(bad)} unsafe_path"})
        for path in bad:
            forged = ArchiveManifest("gemini", str(self.root), (path,), {"activity_1": path}, ())
            with self.subTest(path), self.assertRaises(AdapterError):
                list(ADAPTER.enumerate_records(forged))

    def test_a_link_out_of_the_root_is_refused(self):
        outside = self.root.parent / "outside"
        outside.mkdir()
        (outside / "MyActivity.json").write_text(json.dumps([item("Prompted OUTSIDE")]))
        try:
            os.symlink(outside, self.root / "link", target_is_directory=True)
        except OSError:
            if sys.platform != "win32":
                raise
            import _winapi  # a junction needs no special rights on Windows

            _winapi.CreateJunction(str(outside), str(self.root / "link"))
        self.write([item()])
        source = manifest(self.root, (ACTIVITY, "link/MyActivity.json"))
        self.assertEqual(texts(read(source)), [["hello"]])
        self.assertEqual(self.diagnostics(source), {"1 unsafe_path"})

    def test_a_file_over_the_limit_is_refused(self):
        self.write([item("Prompted " + "x" * 1024 * 1024)], "big/MyActivity.json")
        source = self.write([item()])
        small = GeminiAdapter(MemorySettings(import_max_file_mb=1))
        self.assertEqual(texts(read(source, adapter=small)), [["hello"]])
        self.assertEqual(small.validate(source).diagnostics, ("1 too_large_file",))

    def test_broken_files_are_reported_and_do_not_hide_the_good_one(self):
        good = json.dumps([item()])
        self.write(good[:-5].encode(), "broken/MyActivity.json")
        self.write(f'[{{"header": "Gemini Apps", "x": {"[" * 200_000}'.encode(), "deep/MyActivity.json")
        self.write(b"", "empty/MyActivity.json")
        self.write({"header": "Gemini Apps"}, "object/MyActivity.json")
        source = manifest(self.root, (*manifest(self.root).entries, "missing/MyActivity.json"))
        with self.assertRaises(UnsupportedFormat):
            ADAPTER.validate(source)
        self.write(good.encode())
        source = manifest(self.root, (*source.entries, ACTIVITY))
        self.assertEqual(texts(read(source)), [["hello"]])
        self.assertEqual(self.diagnostics(source), {"2 broken_json_file", "2 unrelated_file", "1 unreadable_file"})

    def test_bad_items_are_skipped_and_counted(self):
        source = self.write([
            item(), None, 7, [], {}, {"title": "Prompted no product"}, item(None), item(["Prompted list"]),
            item(products="Gemini Apps"), item(products=[1]), item("Prompted \u00a0 "), item("Prompted"),
        ])
        self.assertEqual(texts(read(source)), [["hello"]])
        self.assertEqual(self.diagnostics(), {"10 malformed_item", "1 not_a_prompt"})

    def test_an_unreadable_answer_or_time_does_not_lose_the_prompt(self):
        answers = ["text", {"html": "x"}, [{"html": 5}], ["x"], [None]]
        times = ["yesterday", 5, {}, "2026-01-01T00:00:00"]
        source = self.write(
            [item(f"Prompted a{n}", safeHtmlItem=answer) for n, answer in enumerate(answers)]
            + [item(f"Prompted t{n}", time=value) for n, value in enumerate(times)]
        )
        self.assertEqual(texts(read(source)), [[f"a{n}"] for n in range(5)] + [[f"t{n}"] for n in range(4)])
        self.assertEqual(self.diagnostics(), {"5 unreadable_answer", "4 unreadable_time"})
        self.assertTrue(all(record.messages[0].timestamp is None for record, _ in read(source)[5:]))

    def test_a_translated_prompt_survives_an_answer_without_readable_text(self):
        source = self.write([
            item("Etikett: a", safeHtmlItem=[{"html": 5}]),
            item("Etikett: b", safeHtmlItem=[{"html": "<img src='picture.png'>"}]),
            item("Etikett: an event without an answer"),
        ])
        self.assertEqual(texts(read(source)), [["Etikett: a"], ["Etikett: b"]])
        self.assertEqual(self.diagnostics(), {"1 unreadable_answer", "1 not_a_prompt", "2 translated_label_kept"})

    def test_a_translated_export_without_answers_is_not_called_empty(self):
        source = self.write([item("Etikett: SECRET")])
        with self.assertRaisesRegex(UnsupportedFormat, "can be imported.*1 not_a_prompt") as caught:
            ADAPTER.validate(source)
        self.assertNotIn("SECRET", str(caught.exception))
        self.assertIn("prompts whose answer Google left out are not imported", str(ADAPTER.capabilities().limitations))

    def test_a_time_that_does_not_exist_in_utc_is_unreadable(self):
        times = ["0001-01-01T00:00:00+14:00", "9999-12-31T23:59:59-12:00"]
        source = self.write([item(f"Prompted {value}", time=value) for value in times])
        self.assertEqual([record.messages[0].timestamp for record, _ in read(source)], [None, None])
        self.assertEqual(self.diagnostics(), {"2 unreadable_time"})

    def test_a_missing_folder_is_not_blamed_on_the_export(self):
        with self.assertRaises(AdapterError) as caught:
            ADAPTER.validate(manifest(self.root / "gone", [ACTIVITY]))
        self.assertNotIsInstance(caught.exception, UnsupportedFormat)
        self.assertNotIn("gone", str(caught.exception))

    def test_a_file_exactly_at_the_limit_is_read(self):
        small = GeminiAdapter(MemorySettings(import_max_file_mb=1))
        content = json.dumps([item()]).encode().ljust(1024 * 1024)
        self.assertEqual(texts(read(self.write(content), adapter=small)), [["hello"]])
        with self.assertRaisesRegex(UnsupportedFormat, "1 too_large_file"):
            small.validate(self.write(content + b" "))

    def test_a_file_over_the_limit_is_not_read_to_its_end(self):
        source = self.write(json.dumps([item()]).encode().ljust(16 * 1024 * 1024))
        tracemalloc.start()
        self.addCleanup(tracemalloc.stop)
        with self.assertRaises(UnsupportedFormat):
            GeminiAdapter(MemorySettings(import_max_file_mb=1)).validate(source)
        self.assertLess(tracemalloc.get_traced_memory()[1], 8 * 1024 * 1024)

    def test_events_that_are_not_prompts_are_skipped_even_with_an_answer(self):
        answer = [{"html": "<p>x</p>"}]
        self.write([item(), item("Opened a feature", safeHtmlItem=answer)], "english/MyActivity.json")
        self.write([item("Used a feature", safeHtmlItem=answer), item("Etikett: a", safeHtmlItem=answer)],
                   "other/MyActivity.json")
        self.assertEqual(texts(read(manifest(self.root))), [["hello"], ["Etikett: a", "x"]])
        self.assertIn("2 not_a_prompt", self.diagnostics())

    def test_a_product_that_only_contains_the_letters_is_not_gemini(self):
        source = self.write([item(), item("Prompted star signs", products=["Geminids Tracker"])])
        self.assertEqual(texts(read(source)), [["hello"]])

    def test_two_answers_to_the_same_prompt_are_two_records(self):
        source = self.write([item(safeHtmlItem=[{"html": html}]) for html in ("one", "two")])
        pairs = read(source)
        self.assertEqual(texts(pairs), [["hello", "one"], ["hello", "two"]])
        self.assertEqual(len({record.record_id for record, _ in pairs}), 2)

    def test_validate_keeps_what_the_caller_already_reported(self):
        source = replace(self.write([item(), None]), provider="unknown", diagnostics=("1 earlier",))
        checked = ADAPTER.validate(source)
        self.assertEqual((checked.provider, checked.diagnostics), ("gemini", ("1 earlier", "1 malformed_item")))

    def test_invalid_unicode_becomes_a_replacement_character(self):
        broken = json.dumps([item("Prompted a\ud800b\x00c XX")]).encode().replace(b"XX", b"\xff")
        [(record, _)] = read(self.write(b"\xef\xbb\xbf" + broken))
        self.assertEqual(record.messages[0].text, "a\ufffdb\ufffdc \ufffd")
        record.messages[0].text.encode("utf-8")

    def test_the_same_item_twice_is_one_record(self):
        self.write([item(), item(), item(time="2026-01-02T00:00:00Z")])
        source = self.write([item()], "part 2/MyActivity.json")
        self.assertEqual(len({record.record_id for record, _ in read(source)}), 2)
        self.assertEqual(len(read(source)), 2)
        self.assertIn("2 repeated_item", self.diagnostics())

    def test_a_file_that_breaks_after_validation_is_a_failure_not_an_empty_import(self):
        checked = ADAPTER.validate(self.write([item("Prompted SECRET")]))
        self.write(b'[{"header": "SECRET"')
        with self.assertRaises(AdapterError) as caught:
            list(ADAPTER.enumerate_records(checked))
        self.assertNotIn("SECRET", str(caught.exception))
        self.assertNotIn("MyActivity", str(caught.exception))

    def test_the_order_does_not_depend_on_the_manifest(self):
        for name in "abc":
            self.write([item(f"Prompted {name}")], f"{name}/MyActivity.json")
        checked = ADAPTER.validate(manifest(self.root))
        turned = ArchiveManifest("gemini", checked.root, checked.entries[::-1],
                                 dict(reversed(checked.detected_files.items())), ())
        self.assertEqual(list(ADAPTER.enumerate_records(turned)), list(ADAPTER.enumerate_records(checked)))
        self.assertEqual(texts(ADAPTER.enumerate_records(turned)), [["a"], ["b"], ["c"]])
        self.assertEqual(ADAPTER.validate(turned).detected_files, checked.detected_files)


class HtmlToTextTests(unittest.TestCase):
    def test_only_visible_text_is_kept(self):
        for markup, expected in (
            ("<p>a</p><style>x{}</style><!-- hidden --><img src=x onerror=alert(1)><p>b</p>", "a\n\nb"),
            ("1 &lt; 2 &amp;amp; &lt;script&gt;", "1 < 2 &amp; <script>"),
            ("<table><tr><td>a</td><td>b</td></tr><tr><td>c</td></tr></table>", "a | b\nc"),
            ("<pre>if x:\n    y  = 1</pre>", "if x:\n    y  = 1"),
            ("a<br>b <b> c</b>", "a\nb c"),
            ("<b>open <i>tags", "open tags"),
            ('a<img alt="x > HIDDEN" title=\'>\'>b', "ab"),
            ("a < b, it's 5<6", "a < b, it's 5<6"),
            ("<ul>\n<li>a</li>\n<li><p>b</p></li></ul><p>c</p>", "- a\n- b\n\nc"),
            ("a<script>x</script >b<style>never closed", "ab"),
            ("a<!-- never closed <p>b</p>", "a"),
            ("a<!-->b<!--->c<!---->d", "abcd"),
            ("<p>pros - </p><p>cons</p>", "pros -\n\ncons"),
            ("a<hr>b<section>c</section><dl><dt>d</dt><dd>e</dd></dl>", "a\n\nb\n\nc\n\nd\ne"),
            ("", ""),
        ):
            with self.subTest(markup):
                self.assertEqual(html_to_text(markup), expected)

    def test_hostile_markup_is_read_in_one_pass(self):
        started = time.monotonic()
        for piece in ("<div>", "<", "</", "<!", "<!--", "<![x[", "<?", "<a ", "<a b=", "<a b='", '<a b="', "&", "&#",
                      "<script>", "<script></", "<pre>", "<li>", "= ", " \n"):
            with self.subTest(piece):
                self.assertIsInstance(html_to_text(piece * 50_000), str)
        self.assertLess(time.monotonic() - started, 5)  # with html.parser one of these takes minutes

    def test_an_absurd_character_reference_does_not_crash_the_import(self):
        with self.assertRaises(ValueError):
            html_to_text("&#" + "1" * 10_000 + ";")


if __name__ == "__main__":
    unittest.main()
