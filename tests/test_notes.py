"""Agent notes: "a message from the future" that survive snapshot reverts."""

import atexit
import json
import os
import re
import shutil
import stat
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

_HOME = tempfile.mkdtemp(prefix="pmcp-test-notes-home-")
os.environ["PARALLELS_MCP_HOME"] = _HOME
os.environ["PARALLELS_MCP_NO_ELICIT"] = "1"
atexit.register(shutil.rmtree, _HOME, ignore_errors=True)

from parallels_mcp import notes  # noqa: E402
from parallels_mcp.notes import MAX_NOTE_CHARS, MAX_NOTES, add_note, read_notes  # noqa: E402
from parallels_mcp.paths import notes_dir  # noqa: E402

UUID_A = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
UUID_B = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"


class NotesTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.home = Path(tempfile.mkdtemp(prefix="pmcp-test-notes-"))
        self.addCleanup(shutil.rmtree, self.home, ignore_errors=True)
        env = mock.patch.dict(os.environ, {"PARALLELS_MCP_HOME": str(self.home), "PARALLELS_MCP_NO_ELICIT": "1"})
        env.start()
        self.addCleanup(env.stop)

    def texts(self, uuid: str = UUID_A, **kwargs) -> list[str]:
        return [n["text"] for n in read_notes(uuid, **kwargs)]


class AddNoteTests(NotesTestCase):
    def test_a_note_has_a_timestamp_author_kind_and_text(self) -> None:
        entry = add_note(UUID_A, "Installed Docker; reboot needed")
        self.assertEqual(set(entry), {"id", "ts", "author", "kind", "text"})
        self.assertRegex(entry["id"], r"^note-[0-9a-f]{6}$")
        self.assertEqual((entry["author"], entry["kind"], entry["text"]), ("agent", "note", "Installed Docker; reboot needed"))
        self.assertRegex(entry["ts"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")

    def test_author_and_kind_can_be_set(self) -> None:
        entry = add_note(UUID_A, "Reverted to snapshot X", author="user", kind="revert")
        self.assertEqual((entry["author"], entry["kind"]), ("user", "revert"))
        self.assertEqual(read_notes(UUID_A), [entry])

    def test_text_is_stripped(self) -> None:
        self.assertEqual(add_note(UUID_A, "  \n padded \t\n")["text"], "padded")

    def test_empty_notes_are_rejected_and_write_nothing(self) -> None:
        for blank in ("", "   ", "\n\t \n"):
            with self.subTest(blank=blank):
                with self.assertRaisesRegex(ValueError, "must not be empty"):
                    add_note(UUID_A, blank)
        self.assertEqual(read_notes(UUID_A), [])
        self.assertEqual(list(notes_dir().glob("*.jsonl")), [])

    def test_long_notes_are_cut_to_the_limit(self) -> None:
        entry = add_note(UUID_A, "x" * (MAX_NOTE_CHARS + 500))
        self.assertEqual(len(entry["text"]), MAX_NOTE_CHARS)
        self.assertEqual(len(read_notes(UUID_A)[0]["text"]), MAX_NOTE_CHARS)
        self.assertEqual(MAX_NOTE_CHARS, 4000)

    def test_multi_line_and_unicode_text_round_trips(self) -> None:
        text = "step 1\nstep 2\n\tindented\n\u65e5\u672c\u8a9e \U0001f600 caf\u00e9 \"quoted\" back\\slash"
        add_note(UUID_A, text)
        self.assertEqual(self.texts(), [text])

    def test_each_note_is_one_line_in_the_file(self) -> None:
        add_note(UUID_A, "a\nb")
        add_note(UUID_A, "c")
        lines = (notes_dir() / f"{UUID_A}.jsonl").read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 2)
        self.assertEqual(json.loads(lines[0])["text"], "a\nb")

    def test_the_notes_are_private_to_the_user(self) -> None:
        add_note(UUID_A, "secret plan")
        self.assertEqual(stat.S_IMODE((notes_dir() / f"{UUID_A}.jsonl").stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(notes_dir().stat().st_mode), 0o700)

    def test_notes_live_on_the_mac_under_the_state_directory(self) -> None:
        add_note(UUID_A, "x")
        self.assertEqual(notes_dir(), self.home / "notes")
        self.assertTrue((self.home / "notes" / f"{UUID_A}.jsonl").is_file())


class UuidHandlingTests(NotesTestCase):
    def test_uuid_spellings_share_one_file(self) -> None:
        add_note("{" + UUID_A.upper() + "}", "from braces")
        add_note(UUID_A, "from plain")
        self.assertEqual(self.texts(UUID_A.upper()), ["from braces", "from plain"])
        self.assertEqual(self.texts("{" + UUID_A + "}"), ["from braces", "from plain"])
        self.assertEqual([p.name for p in notes_dir().glob("*.jsonl")], [f"{UUID_A}.jsonl"])

    def test_vms_do_not_see_each_others_notes(self) -> None:
        add_note(UUID_A, "for a")
        add_note(UUID_B, "for b")
        self.assertEqual(self.texts(UUID_A), ["for a"])
        self.assertEqual(self.texts(UUID_B), ["for b"])

    def test_the_uuid_cannot_be_used_to_write_outside_the_notes_folder(self) -> None:
        for evil in ("../../escape", "..\\..\\escape", "/etc/passwd", "a/../../b"):
            with self.subTest(uuid=evil):
                add_note(evil, "x")
        outside = [p for p in self.home.rglob("*") if p.is_file() and notes_dir() not in p.parents]
        self.assertEqual(outside, [])
        self.assertFalse((self.home.parent / "escape.jsonl").exists())


class ReadNotesTests(NotesTestCase):
    def test_a_vm_without_notes_has_none(self) -> None:
        self.assertEqual(read_notes(UUID_A), [])
        self.assertEqual(list(notes_dir().glob("*.jsonl")), [])

    def test_notes_come_back_oldest_first(self) -> None:
        for n in range(5):
            add_note(UUID_A, f"note {n}")
        self.assertEqual(self.texts(), [f"note {n}" for n in range(5)])

    def test_limit_returns_the_most_recent_notes(self) -> None:
        for n in range(30):
            add_note(UUID_A, f"note {n:02d}")
        self.assertEqual(self.texts(limit=3), ["note 27", "note 28", "note 29"])
        self.assertEqual(len(self.texts(limit=100)), 30)

    def test_the_default_limit_is_twenty(self) -> None:
        for n in range(25):
            add_note(UUID_A, f"note {n:02d}")
        texts = self.texts()
        self.assertEqual(len(texts), 20)
        self.assertEqual(texts[-1], "note 24")
        self.assertEqual(texts[0], "note 05")

    def test_a_non_positive_limit_still_returns_the_latest_note(self) -> None:
        add_note(UUID_A, "first")
        add_note(UUID_A, "second")
        self.assertEqual(self.texts(limit=0), ["second"])
        self.assertEqual(self.texts(limit=-4), ["second"])

    def test_damaged_lines_are_skipped(self) -> None:
        add_note(UUID_A, "good one")
        with open(notes_dir() / f"{UUID_A}.jsonl", "a", encoding="utf-8") as handle:
            handle.write("this is not json\n{\"half\": \n")
        add_note(UUID_A, "good two")
        self.assertEqual(self.texts(), ["good one", "good two"])

    def test_limit_counts_lines_before_damaged_ones_are_dropped(self) -> None:
        add_note(UUID_A, "one")
        with open(notes_dir() / f"{UUID_A}.jsonl", "a", encoding="utf-8") as handle:
            handle.write("garbage\n")
        self.assertEqual(self.texts(limit=1), [], "the single most recent line is the damaged one")

    def test_notes_containing_unicode_line_separators_are_not_lost(self) -> None:
        # The file is split on "\n" only: str.splitlines() also breaks at U+2028/U+2029/U+0085, which silently lost such notes.
        for text in ("line\u2028separator", "paragraph\u2029separator", "next\u0085line"):
            add_note(UUID_A, text)
        self.assertEqual(self.texts(limit=10), ["line\u2028separator", "paragraph\u2029separator", "next\u0085line"])

    def test_other_control_characters_survive(self) -> None:
        text = "tab\tvt\x0bff\x0cfs\x1cgs\x1drs\x1e end"
        add_note(UUID_A, text)
        self.assertEqual(self.texts(), [text])


class TrimTests(NotesTestCase):
    def line_count(self) -> int:
        return len([line for line in (notes_dir() / f"{UUID_A}.jsonl").read_text(encoding="utf-8").split("\n") if line])

    def test_limits_are_two_hundred_notes_and_four_thousand_characters(self) -> None:
        self.assertEqual((MAX_NOTES, MAX_NOTE_CHARS), (200, 4000))

    def test_the_file_is_left_alone_up_to_twice_the_cap(self) -> None:
        for n in range(MAX_NOTES * 2):
            add_note(UUID_A, f"note {n:03d}")
        self.assertEqual(self.line_count(), MAX_NOTES * 2)
        self.assertEqual(self.texts(limit=1000)[0], "note 000")

    def test_going_past_twice_the_cap_keeps_only_the_newest_two_hundred(self) -> None:
        total = MAX_NOTES * 2 + 1
        for n in range(total):
            add_note(UUID_A, f"note {n:03d}")
        self.assertEqual(self.line_count(), MAX_NOTES)
        kept = self.texts(limit=1000)
        self.assertEqual(len(kept), MAX_NOTES)
        self.assertEqual(kept[0], f"note {total - MAX_NOTES:03d}")
        self.assertEqual(kept[-1], f"note {total - 1:03d}")

    def test_notes_keep_being_added_after_a_trim(self) -> None:
        for n in range(MAX_NOTES * 2 + 1):
            add_note(UUID_A, f"note {n:03d}")
        add_note(UUID_A, "after the trim")
        self.assertEqual(self.line_count(), MAX_NOTES + 1)
        self.assertEqual(self.texts(limit=1), ["after the trim"])

    def test_notes_with_line_separator_characters_are_counted_and_kept_as_one_line_each(self) -> None:
        total = MAX_NOTES * 2 + 1
        for n in range(total):
            add_note(UUID_A, f"note {n:03d} with\u2028a separator\u2029inside")
        self.assertEqual(self.line_count(), MAX_NOTES, "trimmed at the right moment, by notes rather than fragments")
        kept = self.texts(limit=1000)
        self.assertEqual(len(kept), MAX_NOTES)
        self.assertEqual(kept[-1], f"note {total - 1:03d} with\u2028a separator\u2029inside")

    def test_trimming_one_vm_does_not_touch_another(self) -> None:
        add_note(UUID_B, "keep me")
        for n in range(MAX_NOTES * 2 + 1):
            add_note(UUID_A, f"note {n}")
        self.assertEqual(self.texts(UUID_B), ["keep me"])

    def test_the_trimmed_file_stays_private(self) -> None:
        for n in range(MAX_NOTES * 2 + 1):
            add_note(UUID_A, f"note {n}")
        self.assertEqual(stat.S_IMODE((notes_dir() / f"{UUID_A}.jsonl").stat().st_mode), 0o600)

    def test_trim_of_a_missing_file_is_a_no_op(self) -> None:
        notes._trim(notes_dir() / "nothing-here.jsonl")  # must not raise


class DeleteNoteTests(NotesTestCase):
    def test_clear_removes_one_vms_notes_and_counts_them(self) -> None:
        add_note(UUID_A, "one")
        add_note(UUID_A, "two")
        add_note(UUID_B, "other")
        self.assertEqual(notes.delete_notes(UUID_A), 2)
        self.assertEqual(self.texts(), [])
        self.assertEqual(self.texts(UUID_B), ["other"])
        self.assertEqual(notes.delete_notes(UUID_A), 0)


class ConcurrencyTests(NotesTestCase):
    def test_concurrent_writers_lose_and_corrupt_nothing(self) -> None:
        workers, each = 8, 30
        barrier = threading.Barrier(workers)

        def work(n: int) -> None:
            barrier.wait(timeout=10)
            for i in range(each):
                add_note(UUID_A, f"worker {n} note {i} " + "x" * 200)

        threads = [threading.Thread(target=work, args=(n,)) for n in range(workers)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=60)
        texts = self.texts(limit=1000)
        self.assertEqual(len(texts), workers * each)
        found = {re.match(r"worker (\d+) note (\d+) ", t).groups() for t in texts}
        self.assertEqual(len(found), workers * each)


if __name__ == "__main__":
    unittest.main()
