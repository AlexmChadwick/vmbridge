"""The shared, append-only activity log."""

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

_HOME = tempfile.mkdtemp(prefix="pmcp-test-audit-home-")
os.environ["PARALLELS_MCP_HOME"] = _HOME
os.environ["PARALLELS_MCP_NO_ELICIT"] = "1"
atexit.register(shutil.rmtree, _HOME, ignore_errors=True)

from parallels_mcp import audit  # noqa: E402
from parallels_mcp.audit import MAX_BYTES, SESSION_ID, ActivityLog  # noqa: E402

UUID_A = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
UUID_B = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"


class LogTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.home = Path(tempfile.mkdtemp(prefix="pmcp-test-audit-"))
        self.addCleanup(shutil.rmtree, self.home, ignore_errors=True)
        env = mock.patch.dict(os.environ, {"PARALLELS_MCP_HOME": str(self.home), "PARALLELS_MCP_NO_ELICIT": "1"})
        env.start()
        self.addCleanup(env.stop)
        self.path = self.home / "activity.jsonl"
        self.log = ActivityLog(self.path)

    def add(self, summary: str = "did a thing", **overrides):
        fields = {"source": "mac", "action": "vm_click", "summary": summary, "ok": True}
        fields.update(overrides)
        return self.log.record(**fields)

    def raw_lines(self, path: Path | None = None) -> list[str]:
        return (path or self.path).read_text(encoding="utf-8").splitlines()


class RecordTests(LogTestCase):
    def test_record_returns_the_event_it_writes(self) -> None:
        event = self.add(
            "Clicked Save", source="inside:" + UUID_A, action="vm_click", ok=True,
            vm_uuid=UUID_A, vm_name="Ubuntu", client="claude-code",
        )
        self.assertEqual(
            {k: event[k] for k in ("source", "client", "vm", "vm_name", "action", "summary", "ok")},
            {"source": "inside:" + UUID_A, "client": "claude-code", "vm": UUID_A, "vm_name": "Ubuntu",
             "action": "vm_click", "summary": "Clicked Save", "ok": True},
        )
        self.assertEqual(event["session"], SESSION_ID)
        self.assertEqual(event["pid"], os.getpid())
        self.assertEqual(json.loads(self.raw_lines()[0]), event)

    def test_timestamp_is_utc_iso_8601_with_milliseconds(self) -> None:
        ts = self.add()["ts"]
        self.assertRegex(ts, r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z$")

    def test_timestamps_sort_chronologically_as_strings(self) -> None:
        stamps = [self.add(f"event {i}")["ts"] for i in range(5)]
        self.assertEqual(stamps, sorted(stamps), "the control API compares ts values as strings")

    def test_session_id_is_eight_hex_digits(self) -> None:
        self.assertRegex(SESSION_ID, r"^[0-9a-f]{8}$")

    def test_optional_fields_are_present_only_when_given(self) -> None:
        bare = self.add()
        for key in ("error", "duration_ms", "detail"):
            self.assertNotIn(key, bare)
        full = self.add(ok=False, error="boom", duration_ms=0, detail={"x": 1})
        self.assertEqual(full["error"], "boom")
        self.assertEqual(full["duration_ms"], 0, "a zero duration is a real value, not a missing one")
        self.assertEqual(full["detail"], {"x": 1})
        empty = self.add(error="", detail={})
        self.assertNotIn("error", empty)
        self.assertNotIn("detail", empty)

    def test_summary_and_error_are_truncated(self) -> None:
        event = self.add("s" * 900, ok=False, error="e" * 2500)
        self.assertEqual(len(event["summary"]), 500)
        self.assertEqual(len(event["error"]), 1000)
        stored = json.loads(self.raw_lines()[0])
        self.assertEqual((len(stored["summary"]), len(stored["error"])), (500, 1000))

    def test_each_record_is_one_complete_line(self) -> None:
        for i in range(5):
            self.add(f"event {i}")
        text = self.path.read_text(encoding="utf-8")
        self.assertTrue(text.endswith("\n"))
        self.assertEqual(len(text.splitlines()), 5)
        for line in text.splitlines():
            json.loads(line)

    def test_log_file_is_private_to_the_user(self) -> None:
        self.add()
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)

    def test_new_lines_are_appended_not_overwritten(self) -> None:
        self.add("first")
        other = ActivityLog(self.path)  # another process's view of the same file
        other.record(source="cli", action="status", summary="second", ok=True)
        self.assertEqual([e["summary"] for e in self.log.read()], ["first", "second"])

    def test_non_ascii_text_is_stored_as_utf8_and_read_back(self) -> None:
        event = self.add("Öffnen – 日本語 \U0001f600", vm_name="Büro-VM")
        self.assertIn("日本語", self.path.read_text(encoding="utf-8"), "ensure_ascii must be off")
        self.assertEqual(self.log.read()[0]["summary"], event["summary"])
        self.assertEqual(self.log.read(vm="büro-vm")[0]["vm_name"], "Büro-VM")

    def test_default_path_follows_the_state_directory(self) -> None:
        log = ActivityLog()
        self.assertEqual(log.path, self.home / "activity.jsonl")
        log.record(source="user", action="app", summary="hello", ok=True)
        self.assertTrue((self.home / "activity.jsonl").is_file())
        other_home = Path(tempfile.mkdtemp(prefix="pmcp-test-audit-other-"))
        self.addCleanup(shutil.rmtree, other_home, ignore_errors=True)
        with mock.patch.dict(os.environ, {"PARALLELS_MCP_HOME": str(other_home)}):
            self.assertEqual(log.path, other_home / "activity.jsonl")
            self.assertEqual(log.read(), [])

    def test_default_rotation_threshold_is_five_megabytes(self) -> None:
        self.assertEqual(MAX_BYTES, 5 * 1024 * 1024)
        self.assertEqual(ActivityLog(self.path)._max_bytes, MAX_BYTES)

    def test_concurrent_writers_never_interleave_lines(self) -> None:
        threads_n, each = 8, 40
        barrier = threading.Barrier(threads_n)

        def work(n: int) -> None:
            barrier.wait(timeout=10)
            for i in range(each):
                self.add(f"t{n}-{i}" + "x" * 300, vm_uuid=UUID_A)

        threads = [threading.Thread(target=work, args=(n,)) for n in range(threads_n)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=60)
        lines = self.raw_lines()
        self.assertEqual(len(lines), threads_n * each)
        for line in lines:
            json.loads(line)


class ReadTests(LogTestCase):
    def fill(self) -> None:
        self.add("e1", source="mac", vm_uuid=UUID_A, vm_name="Ubuntu Dev")
        self.add("e2", source="inside:" + UUID_B, vm_uuid=UUID_B, vm_name="Windows 11")
        self.add("e3", source="user", vm_uuid=UUID_A, vm_name="Ubuntu Dev")
        self.add("e4", source="mac", vm_uuid=UUID_B, vm_name="Windows 11")
        self.add("e5", source="cli")

    def summaries(self, **kwargs) -> list[str]:
        return [e["summary"] for e in self.log.read(**kwargs)]

    def test_round_trip_returns_events_oldest_first(self) -> None:
        sent = [self.add(f"event {i}") for i in range(6)]
        self.assertEqual(self.log.read(), sent)

    def test_limit_keeps_the_most_recent_events_in_order(self) -> None:
        for i in range(10):
            self.add(f"event {i}")
        self.assertEqual(self.summaries(limit=3), ["event 7", "event 8", "event 9"])
        self.assertEqual(len(self.log.read(limit=100)), 10)

    def test_a_non_positive_limit_still_returns_the_latest_event(self) -> None:
        for i in range(3):
            self.add(f"event {i}")
        self.assertEqual(self.summaries(limit=0), ["event 2"])
        self.assertEqual(self.summaries(limit=-5), ["event 2"])

    def test_default_limit_is_one_hundred(self) -> None:
        for i in range(130):
            self.add(f"event {i:03d}")
        events = self.log.read()
        self.assertEqual(len(events), 100)
        self.assertEqual(events[-1]["summary"], "event 129")

    def test_filter_by_vm_uuid_ignores_case_braces_and_whitespace(self) -> None:
        self.fill()
        for spelling in (UUID_A, UUID_A.upper(), "{" + UUID_A + "}", "  {" + UUID_A.upper() + "}  "):
            with self.subTest(spelling=spelling):
                self.assertEqual(self.summaries(vm=spelling), ["e1", "e3"])

    def test_filter_by_vm_name_is_case_insensitive(self) -> None:
        self.fill()
        self.assertEqual(self.summaries(vm="ubuntu dev"), ["e1", "e3"])
        self.assertEqual(self.summaries(vm="WINDOWS 11"), ["e2", "e4"])

    def test_filter_by_an_unknown_vm_returns_nothing(self) -> None:
        self.fill()
        self.assertEqual(self.summaries(vm="nope"), [])
        self.assertEqual(self.summaries(vm="Ubuntu"), [], "names must match exactly, not as prefixes")

    def test_an_empty_vm_filter_means_no_filter(self) -> None:
        self.fill()
        self.assertEqual(len(self.log.read(vm="")), 5)
        self.assertEqual(len(self.log.read(vm=None)), 5)

    def test_filter_by_source_matches_prefixes(self) -> None:
        self.fill()
        self.assertEqual(self.summaries(source="mac"), ["e1", "e4"])
        self.assertEqual(self.summaries(source="user"), ["e3"])
        self.assertEqual(self.summaries(source="inside"), ["e2"])
        self.assertEqual(self.summaries(source="inside:" + UUID_B), ["e2"])
        self.assertEqual(self.summaries(source="inside:" + UUID_A), [])
        self.assertEqual(self.summaries(source="cli"), ["e5"])

    def test_vm_and_source_filters_combine(self) -> None:
        self.fill()
        self.assertEqual(self.summaries(vm=UUID_B, source="mac"), ["e4"])
        self.assertEqual(self.summaries(vm=UUID_A, source="inside"), [])

    def test_limit_applies_after_filtering(self) -> None:
        for i in range(6):
            self.add(f"a{i}", vm_uuid=UUID_A)
            self.add(f"b{i}", vm_uuid=UUID_B)
        self.assertEqual(self.summaries(vm=UUID_A, limit=2), ["a4", "a5"])

    def test_events_without_a_vm_are_excluded_by_a_vm_filter(self) -> None:
        self.add("global", vm_uuid=None)
        self.assertEqual(self.summaries(vm=UUID_A), [])
        self.assertEqual(self.summaries(), ["global"])

    def test_missing_file_reads_as_empty(self) -> None:
        self.assertEqual(self.log.read(), [])

    def test_corrupt_and_blank_lines_are_skipped(self) -> None:
        self.add("before")
        with open(self.path, "a", encoding="utf-8") as handle:
            handle.write("not json at all\n\n   \n{\"half\": \n")
        self.add("after")
        with open(self.path, "a", encoding="utf-8") as handle:
            handle.write('{"ts": "2099-01-01T00:00:00.000Z", "summary": "torn')  # no newline: a write cut short
        self.assertEqual(self.summaries(), ["before", "after"])


class RotationTests(LogTestCase):
    def setUp(self) -> None:
        super().setUp()
        # Measure one line so the threshold can be expressed in whole events.
        probe = ActivityLog(self.home / "probe.jsonl")
        probe.record(source="mac", action="vm_click", summary="event 00", ok=True)
        self.line = (self.home / "probe.jsonl").stat().st_size
        self.log = ActivityLog(self.path, max_bytes=2 * self.line)
        self.rotated = self.home / "activity.1.jsonl"

    def event(self, n: int):
        return self.add(f"event {n:02d}")

    def test_nothing_rotates_below_the_threshold(self) -> None:
        self.event(0)
        self.event(1)
        self.assertFalse(self.rotated.exists())
        self.assertEqual(len(self.raw_lines()), 2)

    def test_the_file_rotates_to_dot_one_when_it_reaches_max_bytes(self) -> None:
        for n in range(3):
            self.event(n)
        self.assertTrue(self.rotated.exists())
        self.assertEqual([json.loads(l)["summary"] for l in self.raw_lines(self.rotated)], ["event 00", "event 01"])
        self.assertEqual([json.loads(l)["summary"] for l in self.raw_lines()], ["event 02"])

    def test_reading_continues_across_the_rotated_file_in_order(self) -> None:
        sent = [self.event(n) for n in range(3)]
        self.assertEqual(self.log.read(), sent)
        self.assertEqual([e["summary"] for e in self.log.read(limit=2)], ["event 01", "event 02"])

    def test_filters_see_events_in_the_rotated_file(self) -> None:
        self.add("old", vm_uuid=UUID_A, source="user")
        self.add("older-neighbour", vm_uuid=UUID_B)
        self.add("new", vm_uuid=UUID_A, source="mac")
        self.assertTrue(self.rotated.exists())
        self.assertEqual([e["summary"] for e in self.log.read(vm=UUID_A)], ["old", "new"])
        self.assertEqual([e["summary"] for e in self.log.read(source="user")], ["old"])

    def test_only_one_rotated_generation_is_kept(self) -> None:
        for n in range(5):
            self.event(n)
        self.assertEqual([e["summary"] for e in self.log.read(limit=100)], ["event 02", "event 03", "event 04"])

    def test_a_failed_rotation_does_not_lose_the_new_event(self) -> None:
        self.event(0)
        self.event(1)
        with mock.patch("parallels_mcp.audit.os.replace", side_effect=OSError("denied")):
            event = self.event(2)
        self.assertEqual([e["summary"] for e in self.log.read()], ["event 00", "event 01", event["summary"]])


class ResilienceTests(LogTestCase):
    """The log must never break the action it describes."""

    def test_unwritable_location_does_not_raise_and_still_returns_the_event(self) -> None:
        log = ActivityLog(self.home / "missing-directory" / "deeper" / "activity.jsonl")
        event = log.record(source="mac", action="vm_click", summary="hi", ok=True)
        self.assertEqual(event["summary"], "hi")
        self.assertFalse((self.home / "missing-directory").exists())
        self.assertEqual(log.read(), [])

    def test_a_directory_in_place_of_the_log_file_does_not_raise(self) -> None:
        (self.home / "as-dir").mkdir()
        log = ActivityLog(self.home / "as-dir")
        self.assertEqual(log.record(source="mac", action="a", summary="x", ok=True)["summary"], "x")

    @unittest.skipIf(not hasattr(os, "geteuid") or os.geteuid() == 0, "root ignores directory permissions")
    def test_a_read_only_directory_does_not_raise(self) -> None:
        locked = self.home / "locked"
        locked.mkdir()
        os.chmod(locked, 0o500)
        self.addCleanup(os.chmod, locked, 0o700)
        log = ActivityLog(locked / "activity.jsonl")
        self.assertEqual(log.record(source="mac", action="a", summary="x", ok=True)["summary"], "x")
        self.assertFalse((locked / "activity.jsonl").exists())

    def test_an_os_error_while_writing_does_not_raise(self) -> None:
        with mock.patch("parallels_mcp.audit.os.write", side_effect=OSError("disk full")):
            event = self.add("still returned")
        self.assertEqual(event["summary"], "still returned")

    def test_an_os_error_while_checking_the_size_does_not_raise(self) -> None:
        self.add("first")
        with mock.patch.object(Path, "stat", side_effect=PermissionError("nope")):
            event = self.log.record(source="mac", action="a", summary="second", ok=True)
        self.assertEqual(event["summary"], "second")

    def test_unserialisable_detail_does_not_break_the_caller(self) -> None:
        # Fixed: json.dumps() used to run outside the try/except, so a Path or set in `detail` raised out of record().
        event = self.log.record(source="mac", action="a", summary="x", ok=True, detail={"path": Path("/tmp/x"), "tags": {"a"}})
        self.assertEqual(event["summary"], "x")
        stored = self.log.read()[0]
        self.assertEqual(stored["summary"], "x")
        self.assertEqual(stored["detail"]["path"], "/tmp/x", "values JSON cannot represent are written as their text")

    def test_a_detail_that_cannot_be_serialised_at_all_is_dropped_without_raising(self) -> None:
        circular: dict = {}
        circular["self"] = circular
        event = self.log.record(source="mac", action="a", summary="x", ok=True, detail=circular)
        self.assertEqual(event["summary"], "x")
        later = self.add("still works afterwards")
        self.assertEqual(self.log.read()[-1]["summary"], later["summary"])


if __name__ == "__main__":
    unittest.main()
