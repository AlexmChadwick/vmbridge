"""Reading, writing and listing guest files, and where files handed to the user land."""

import asyncio
import atexit
import base64
import json
import os
import re
import shutil
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

_HOME = tempfile.mkdtemp(prefix="pmcp-test-files-home-")
os.environ["PARALLELS_MCP_HOME"] = _HOME
os.environ["PARALLELS_MCP_NO_ELICIT"] = "1"
atexit.register(shutil.rmtree, _HOME, ignore_errors=True)

from parallels_mcp import files  # noqa: E402
from parallels_mcp.files import (  # noqa: E402
    DEFAULT_READ_BYTES,
    MAX_READ_BYTES,
    WINDOWS_CHUNK,
    DirListing,
    GuestFileError,
    GuestFileService,
    describe_listing,
    outbox_target,
)
from parallels_mcp.guest import GuestExecResult  # noqa: E402

VM = "Test VM"
UUID = "11111111-1111-1111-1111-111111111111"


def reply(stdout: str = "", stderr: str = "", returncode: int = 0) -> GuestExecResult:
    return GuestExecResult(
        vm=VM, uuid=UUID, command=["fake"], returncode=returncode, ok=returncode == 0, stdout=stdout, stderr=stderr, ran_as="tester"
    )


def b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


class FakeVms:
    def __init__(self, family: str) -> None:
        self.family = family

    async def os_family(self, vm: str) -> str:
        return self.family


class FakeGuest:
    """Stands in for GuestService: records execute/run_shell calls and answers with canned GuestExecResults."""

    def __init__(self, family: str = "linux") -> None:
        self.vms = FakeVms(family)
        self.executed: list[tuple[str, list[str], dict[str, Any]]] = []
        self.shells: list[tuple[str, str, dict[str, Any]]] = []
        self.execute_replies: list[GuestExecResult] = [reply()]
        self.shell_replies: list[GuestExecResult] = [reply()]

    @staticmethod
    def _next(replies: list[GuestExecResult]) -> GuestExecResult:
        return replies.pop(0) if len(replies) > 1 else replies[0]

    async def execute(self, vm: str, command: list[str], **kwargs: Any) -> GuestExecResult:
        self.executed.append((vm, command, kwargs))
        return self._next(self.execute_replies)

    async def run_shell(self, vm: str, script: str, **kwargs: Any) -> GuestExecResult:
        self.shells.append((vm, script, kwargs))
        return self._next(self.shell_replies)


class FileServiceTestCase(unittest.IsolatedAsyncioTestCase):
    family = "linux"

    def setUp(self) -> None:
        self.guest = FakeGuest(self.family)
        self.service = GuestFileService(self.guest)  # type: ignore[arg-type]


# ================================================================================================
# read
# ================================================================================================


class ReadPosixTests(FileServiceTestCase):
    async def read(self, stdout: str, **kwargs: Any):
        self.guest.execute_replies = [reply(stdout)]
        return await self.service.read(VM, "/home/me/notes.txt", **kwargs)

    async def test_parses_the_size_line_and_base64_body(self) -> None:
        result = await self.read("11\n" + b64(b"hello world"))
        self.assertEqual(
            (result.vm, result.path, result.size, result.offset, result.bytes_read, result.encoding, result.content, result.eof),
            (VM, "/home/me/notes.txt", 11, 0, 11, "utf-8", "hello world", True),
        )

    async def test_the_guest_gets_the_path_offset_and_limit_as_separate_arguments(self) -> None:
        await self.read("5\n" + b64(b"abcde"), offset=3, max_bytes=100)
        vm, command, kwargs = self.guest.executed[0]
        self.assertEqual(vm, VM)
        self.assertEqual(command, ["sh", "-c", files._READ_POSIX, "pmcp-read", "/home/me/notes.txt", "3", "100"])
        self.assertFalse(kwargs["admin"])
        self.assertEqual(kwargs["output_limit"], MAX_READ_BYTES * 2)

    async def test_hostile_paths_are_never_interpolated_into_the_script(self) -> None:
        hostile = "/tmp/it's a $(rm -rf ~) \"file\"; `reboot`\n.txt"
        self.guest.execute_replies = [reply("0")]
        await self.service.read(VM, hostile)
        command = self.guest.executed[0][1]
        self.assertEqual(command[4], hostile)
        self.assertNotIn(hostile, command[2])

    async def test_a_default_read_is_256_kib(self) -> None:
        await self.read("0")
        self.assertEqual(self.guest.executed[0][1][-1], str(DEFAULT_READ_BYTES))
        self.assertEqual(DEFAULT_READ_BYTES, 256 * 1024)

    async def test_max_bytes_is_clamped_between_one_byte_and_four_mib(self) -> None:
        for given, sent in ((0, "1"), (-9, "1"), (10**9, str(MAX_READ_BYTES))):
            with self.subTest(max_bytes=given):
                await self.read("0", max_bytes=given)
                self.assertEqual(self.guest.executed[-1][1][-1], sent)
        self.assertEqual(MAX_READ_BYTES, 4 * 1024 * 1024)

    async def test_a_negative_offset_is_rejected_before_anything_runs(self) -> None:
        with self.assertRaisesRegex(ValueError, "offset"):
            await self.read("0", offset=-1)
        self.assertEqual(self.guest.executed, [])

    async def test_a_partial_read_reports_more_data_remains(self) -> None:
        first = await self.read("100\n" + b64(b"x" * 10), max_bytes=10)
        self.assertEqual((first.size, first.bytes_read, first.eof), (100, 10, False))
        middle = await self.read("100\n" + b64(b"x" * 10), offset=50, max_bytes=10)
        self.assertFalse(middle.eof)
        last = await self.read("100\n" + b64(b"x" * 10), offset=90, max_bytes=10)
        self.assertTrue(last.eof)
        self.assertEqual(last.offset, 90)

    async def test_reading_at_or_past_the_end_is_an_empty_eof(self) -> None:
        for offset in (5, 10, 500):
            with self.subTest(offset=offset):
                result = await self.read("5", offset=offset)
                self.assertEqual((result.content, result.bytes_read, result.eof, result.size), ("", 0, True, 5))

    async def test_an_empty_file(self) -> None:
        result = await self.read("0")
        self.assertEqual((result.size, result.content, result.encoding, result.eof), (0, "", "utf-8", True))

    async def test_utf8_text_is_returned_as_text(self) -> None:
        text = "h\u00e9llo \u65e5\u672c\u8a9e \U0001f600\nline two"
        result = await self.read(f"{len(text.encode())}\n" + b64(text.encode()))
        self.assertEqual((result.encoding, result.content), ("utf-8", text))
        self.assertEqual(result.bytes_read, len(text.encode()), "bytes, not characters")

    async def test_binary_data_is_returned_as_base64_and_round_trips(self) -> None:
        data = bytes(range(256)) + b"\xff\xfe\x00\x80"
        result = await self.read(f"{len(data)}\n" + b64(data))
        self.assertEqual(result.encoding, "base64")
        self.assertEqual(base64.b64decode(result.content), data)
        self.assertEqual(result.bytes_read, len(data))

    async def test_a_character_cut_by_the_chunk_boundary_is_left_for_the_next_read(self) -> None:
        data = "\u65e5\u672c".encode()[:4]  # one whole character and the first byte of the next
        result = await self.read(f"6\n" + b64(data), max_bytes=4)
        self.assertEqual((result.encoding, result.content), ("utf-8", "\u65e5"))
        self.assertEqual(result.bytes_read, 3, "the next read starts at the cut character")
        self.assertFalse(result.eof)

    async def test_a_cut_character_at_the_end_of_the_file_is_binary(self) -> None:
        data = "\u65e5\u672c".encode()[:4]  # the file itself ends mid-character
        result = await self.read(f"4\n" + b64(data), max_bytes=4)
        self.assertEqual(result.encoding, "base64")
        self.assertEqual(base64.b64decode(result.content), data)
        self.assertTrue(result.eof)

    async def test_a_chunk_holding_only_part_of_a_character_still_makes_progress(self) -> None:
        data = "\u65e5".encode()[:2]
        result = await self.read(f"3\n" + b64(data), max_bytes=2)
        self.assertEqual((result.encoding, result.bytes_read), ("base64", 2))

    async def test_a_read_that_starts_on_a_continuation_byte_stays_text(self) -> None:
        # "héll": offset 2 is the second byte of é. The text is "ll" and the byte count still covers é's tail.
        raw = "héll".encode()
        chunk = raw[2:5]
        result = await self.read(f"{len(raw)}\n" + b64(chunk), offset=2, max_bytes=3)
        self.assertEqual((result.encoding, result.content, result.bytes_read, result.offset), ("utf-8", "ll", 3, 2))
        self.assertTrue(result.eof)

    async def test_nul_bytes_in_valid_utf8_stay_text(self) -> None:
        result = await self.read("3\n" + b64(b"a\x00b"))
        self.assertEqual((result.encoding, result.content), ("utf-8", "a\x00b"))

    async def test_failures_surface_the_guests_message(self) -> None:
        self.guest.execute_replies = [reply(stderr="No such file: /nope", returncode=2)]
        with self.assertRaisesRegex(GuestFileError, "No such file: /nope"):
            await self.service.read(VM, "/nope")

    async def test_failures_without_a_message_mention_the_exit_code(self) -> None:
        self.guest.execute_replies = [reply(returncode=7)]
        with self.assertRaisesRegex(GuestFileError, r"could not read /nope \(exit 7\)"):
            await self.service.read(VM, "/nope")

    async def test_garbage_output_is_reported_not_trusted(self) -> None:
        for stdout in ("", "garbage", "bash: warning: setlocale\n5\nAAAA"):
            with self.subTest(stdout=stdout):
                self.guest.execute_replies = [reply(stdout)]
                with self.assertRaisesRegex(GuestFileError, "unexpected output"):
                    await self.service.read(VM, "/x")

    async def test_admin_is_forwarded(self) -> None:
        self.guest.execute_replies = [reply("0")]
        await self.service.read(VM, "/etc/shadow", admin=True)
        self.assertTrue(self.guest.executed[0][2]["admin"])

    async def test_surrounding_whitespace_around_the_body_is_tolerated(self) -> None:
        result = await self.read("3\n  " + b64(b"abc") + "  \n")
        self.assertEqual(result.content, "abc")


class ReadOtherFamiliesTests(unittest.IsolatedAsyncioTestCase):
    async def test_macos_and_unknown_guests_use_the_same_posix_script(self) -> None:
        for family in ("macos", "other"):
            with self.subTest(family=family):
                guest = FakeGuest(family)
                guest.execute_replies = [reply("2\n" + b64(b"hi"))]
                result = await GuestFileService(guest).read(VM, "/Users/me/a.txt")  # type: ignore[arg-type]
                self.assertEqual(result.content, "hi")
                self.assertEqual(guest.executed[0][1][:4], ["sh", "-c", files._READ_POSIX, "pmcp-read"])
                self.assertEqual(guest.shells, [])


class ReadWindowsTests(FileServiceTestCase):
    family = "windows"

    async def test_windows_reads_through_powershell_with_a_quoted_path(self) -> None:
        self.guest.shell_replies = [reply("11\r\n" + b64(b"hello world"))]
        result = await self.service.read(VM, r"C:\Users\it's me\a.txt", offset=4, max_bytes=50, admin=True)
        self.assertEqual((result.size, result.content, result.offset, result.eof), (11, "hello world", 4, True))
        self.assertEqual(self.guest.executed, [])
        _, script, kwargs = self.guest.shells[0]
        self.assertIn(r"$p = 'C:\Users\it''s me\a.txt';", script)
        self.assertIn("Seek(4, 'Begin')", script)
        self.assertIn("byte[] 50", script)
        self.assertTrue(kwargs["admin"])
        self.assertEqual(kwargs["output_limit"], MAX_READ_BYTES * 2)

    async def test_crlf_after_the_size_is_handled(self) -> None:
        self.guest.shell_replies = [reply("3\r\n" + b64(b"abc"))]
        self.assertEqual((await self.service.read(VM, "C:/a")).size, 3)

    async def test_failures_and_garbage(self) -> None:
        self.guest.shell_replies = [reply(stderr="No such file: C:\\x", returncode=2)]
        with self.assertRaisesRegex(GuestFileError, "No such file"):
            await self.service.read(VM, "C:\\x")
        self.guest.shell_replies = [reply("not a number\n...")]
        with self.assertRaisesRegex(GuestFileError, "unexpected output"):
            await self.service.read(VM, "C:\\x")


# ================================================================================================
# write
# ================================================================================================


class WritePosixTests(FileServiceTestCase):
    async def test_content_travels_on_stdin_as_raw_bytes(self) -> None:
        self.guest.execute_replies = [reply("11")]
        result = await self.service.write(VM, "/home/me/out.txt", "hello world")
        vm, command, kwargs = self.guest.executed[0]
        self.assertEqual(command, ["sh", "-c", files._WRITE_POSIX, "pmcp-write", "/home/me/out.txt", "replace", "1"])
        self.assertEqual(kwargs["stdin"], b"hello world")
        self.assertIsInstance(kwargs["stdin"], bytes)
        self.assertFalse(kwargs["admin"])
        self.assertEqual((result.vm, result.path, result.bytes_written, result.appended), (VM, "/home/me/out.txt", 11, False))
        self.assertEqual(self.guest.shells, [])

    async def test_text_is_encoded_as_utf8_and_counted_in_bytes(self) -> None:
        result = await self.service.write(VM, "/x", "h\u00e9llo \U0001f600")
        self.assertEqual(self.guest.executed[0][2]["stdin"], "h\u00e9llo \U0001f600".encode("utf-8"))
        self.assertEqual(result.bytes_written, len("h\u00e9llo \U0001f600".encode("utf-8")))

    async def test_bytes_pass_through_untouched(self) -> None:
        data = bytes(range(256)) * 3
        result = await self.service.write(VM, "/x.bin", data)
        self.assertEqual(self.guest.executed[0][2]["stdin"], data)
        self.assertEqual(result.bytes_written, len(data))
        await self.service.write(VM, "/x.bin", bytearray(b"abc"))
        self.assertEqual(self.guest.executed[1][2]["stdin"], b"abc")

    async def test_append_and_make_dirs_flags(self) -> None:
        await self.service.write(VM, "/x", "a", append=True, make_dirs=False)
        command = self.guest.executed[0][1]
        self.assertEqual(command[-2:], ["append", "0"])
        result = await self.service.write(VM, "/x", "a", append=True)
        self.assertTrue(result.appended)
        self.assertEqual(self.guest.executed[1][1][-2:], ["append", "1"])

    async def test_empty_content_is_allowed(self) -> None:
        result = await self.service.write(VM, "/x", "")
        self.assertEqual(self.guest.executed[0][2]["stdin"], b"")
        self.assertEqual(result.bytes_written, 0)

    async def test_hostile_paths_are_arguments_not_script_text(self) -> None:
        hostile = "/tmp/$(touch pwned) ; rm -rf ~ \"x\""
        await self.service.write(VM, hostile, "data")
        command = self.guest.executed[0][1]
        self.assertEqual(command[4], hostile)
        self.assertNotIn("pwned", command[2])

    async def test_admin_is_forwarded(self) -> None:
        await self.service.write(VM, "/etc/x", "data", admin=True)
        self.assertTrue(self.guest.executed[0][2]["admin"])

    async def test_failures_surface_the_guests_message_or_exit_code(self) -> None:
        self.guest.execute_replies = [reply(stderr="Permission denied", returncode=6)]
        with self.assertRaisesRegex(GuestFileError, "Permission denied"):
            await self.service.write(VM, "/root/x", "data")
        self.guest.execute_replies = [reply(returncode=5)]
        with self.assertRaisesRegex(GuestFileError, r"could not write /root/x \(exit 5\)"):
            await self.service.write(VM, "/root/x", "data")

    async def test_macos_writes_the_same_way(self) -> None:
        guest = FakeGuest("macos")
        await GuestFileService(guest).write(VM, "/Users/me/x", "data")  # type: ignore[arg-type]
        self.assertEqual(guest.executed[0][1][:4], ["sh", "-c", files._WRITE_POSIX, "pmcp-write"])


class WriteWindowsTests(FileServiceTestCase):
    family = "windows"

    def chunks_of(self, script: str) -> str:
        match = re.search(r"FromBase64String\('([A-Za-z0-9+/=]*)'\)", script)
        self.assertIsNotNone(match, script)
        return match.group(1)

    def decoded(self) -> bytes:
        return b"".join(base64.b64decode(self.chunks_of(script)) for _, script, _ in self.guest.shells)

    def mode_of(self, script: str) -> str:
        match = re.search(r"\[IO\.File\]::Open\(\$p, '(\w+)', 'Write'\)", script)
        self.assertIsNotNone(match, script)
        return match.group(1)

    async def test_a_small_file_is_written_in_one_command(self) -> None:
        result = await self.service.write(VM, r"C:\Temp\it's.txt", "hello")
        self.assertEqual(self.guest.executed, [], "Windows has no stdin channel: content travels in the command line")
        self.assertEqual(len(self.guest.shells), 1)
        _, script, kwargs = self.guest.shells[0]
        self.assertIn(r"$p = 'C:\Temp\it''s.txt';", script)
        self.assertEqual(self.chunks_of(script), b64(b"hello"))
        self.assertEqual(self.mode_of(script), "Create")
        self.assertIn("New-Item -ItemType Directory", script)
        self.assertFalse(kwargs["admin"])
        self.assertEqual((result.bytes_written, result.appended), (5, False))

    async def test_large_content_is_split_into_independently_valid_chunks(self) -> None:
        data = os.urandom(4501)  # 6004 base64 characters: one more than a chunk holds
        result = await self.service.write(VM, r"C:\Temp\big.bin", data)
        self.assertEqual(len(self.guest.shells), 2)
        lengths = [len(self.chunks_of(script)) for _, script, _ in self.guest.shells]
        self.assertEqual(lengths, [WINDOWS_CHUNK, 4])
        self.assertEqual(WINDOWS_CHUNK % 4, 0, "chunks must be whole base64 quanta to decode on their own")
        self.assertEqual(self.decoded(), data)
        self.assertEqual(result.bytes_written, 4501, "bytes of content, not characters sent")

    async def test_exactly_one_full_chunk_needs_one_command(self) -> None:
        await self.service.write(VM, "C:\\a", b"x" * 4500)
        self.assertEqual(len(self.guest.shells), 1)
        self.assertEqual(len(self.chunks_of(self.guest.shells[0][1])), WINDOWS_CHUNK)

    async def test_many_chunks_reassemble_to_the_original(self) -> None:
        data = os.urandom(30000)
        await self.service.write(VM, "C:\\a", data)
        self.assertEqual(len(self.guest.shells), -(-len(b64(data)) // WINDOWS_CHUNK))
        self.assertEqual(self.decoded(), data)

    async def test_only_the_first_chunk_creates_and_makes_directories(self) -> None:
        await self.service.write(VM, "C:\\a\\b", os.urandom(13000))
        scripts = [script for _, script, _ in self.guest.shells]
        self.assertGreaterEqual(len(scripts), 3)
        self.assertEqual([self.mode_of(s) for s in scripts], ["Create"] + ["Append"] * (len(scripts) - 1))
        self.assertIn("New-Item -ItemType Directory", scripts[0])
        for later in scripts[1:]:
            self.assertNotIn("New-Item", later)

    async def test_append_mode_appends_from_the_first_chunk(self) -> None:
        result = await self.service.write(VM, "C:\\a", os.urandom(5000), append=True)
        self.assertEqual({self.mode_of(script) for _, script, _ in self.guest.shells}, {"Append"})
        self.assertTrue(result.appended)

    async def test_make_dirs_false_skips_directory_creation(self) -> None:
        await self.service.write(VM, "C:\\a\\b", "x", make_dirs=False)
        self.assertNotIn("New-Item", self.guest.shells[0][1])

    async def test_empty_content_still_creates_the_file(self) -> None:
        result = await self.service.write(VM, "C:\\empty.txt", "")
        self.assertEqual(len(self.guest.shells), 1)
        self.assertEqual(self.chunks_of(self.guest.shells[0][1]), "")
        self.assertEqual(self.mode_of(self.guest.shells[0][1]), "Create")
        self.assertEqual(result.bytes_written, 0)

    async def test_a_failing_chunk_stops_the_write(self) -> None:
        self.guest.shell_replies = [reply(), reply(stderr="disk full", returncode=1), reply()]
        with self.assertRaisesRegex(GuestFileError, "disk full"):
            await self.service.write(VM, "C:\\a", os.urandom(20000))
        self.assertEqual(len(self.guest.shells), 2, "no further chunks after a failure")

    async def test_failure_without_a_message_mentions_the_exit_code(self) -> None:
        self.guest.shell_replies = [reply(returncode=9)]
        with self.assertRaisesRegex(GuestFileError, r"could not write C:\\a \(exit 9\)"):
            await self.service.write(VM, "C:\\a", "x")

    async def test_admin_is_forwarded_for_every_chunk(self) -> None:
        await self.service.write(VM, "C:\\a", os.urandom(9000), admin=True)
        self.assertTrue(all(kwargs["admin"] for _, _, kwargs in self.guest.shells))

    async def test_utf8_text_round_trips_through_the_chunks(self) -> None:
        text = "\u65e5\u672c\u8a9e \U0001f600 " * 800
        await self.service.write(VM, "C:\\a", text)
        self.assertEqual(self.decoded().decode("utf-8"), text)


# ================================================================================================
# list_dir
# ================================================================================================

LINUX_LISTING = "\n".join(
    [
        "f\t1234\t1700000000.5000000000\tnotes.txt",
        "d\t4096\t1700000100.0000000000\tsub dir",
        "l\t11\t1700000200.0000000000\tlink-to-notes",
        "p\t0\t1700000300.0000000000\tfifo",
        "f\t0\t0\t.hidden",
    ]
)


class ListDirPosixTests(FileServiceTestCase):
    async def list(self, stdout: str, **kwargs: Any) -> DirListing:
        self.guest.execute_replies = [reply(stdout)]
        return await self.service.list_dir(VM, "/home/me", **kwargs)

    async def test_parses_the_find_printf_format(self) -> None:
        listing = await self.list(LINUX_LISTING)
        self.assertEqual((listing.vm, listing.path, listing.truncated), (VM, "/home/me", False))
        self.assertEqual(
            [(e.name, e.type, e.size, e.modified) for e in listing.entries],
            [
                ("notes.txt", "file", 1234, "2023-11-14T22:13:20Z"),
                ("sub dir", "dir", 4096, "2023-11-14T22:15:00Z"),
                ("link-to-notes", "link", 11, "2023-11-14T22:16:40Z"),
                ("fifo", "other", 0, "2023-11-14T22:18:20Z"),
                (".hidden", "file", 0, "1970-01-01T00:00:00Z"),
            ],
        )

    async def test_the_script_gets_the_path_and_one_more_than_the_limit(self) -> None:
        await self.list("", limit=10)
        _, command, kwargs = self.guest.executed[0]
        self.assertEqual(command, ["sh", "-c", files._LIST_LINUX, "pmcp-ls", "/home/me", "11"])
        self.assertEqual(kwargs["output_limit"], 2_000_000)
        self.assertFalse(kwargs["admin"])

    async def test_more_entries_than_the_limit_are_cut_and_flagged(self) -> None:
        lines = "\n".join(f"f\t1\t1700000000.0\tfile{i}" for i in range(6))
        listing = await self.list(lines, limit=5)
        self.assertTrue(listing.truncated)
        self.assertEqual([e.name for e in listing.entries], [f"file{i}" for i in range(5)])
        exact = await self.list("\n".join(f"f\t1\t1700000000.0\tfile{i}" for i in range(5)), limit=5)
        self.assertFalse(exact.truncated)
        self.assertEqual(len(exact.entries), 5)

    async def test_limit_is_clamped(self) -> None:
        await self.list("", limit=0)
        self.assertEqual(self.guest.executed[-1][1][-1], "2")
        await self.list("", limit=10**9)
        self.assertEqual(self.guest.executed[-1][1][-1], "5001")
        await self.list("")
        self.assertEqual(self.guest.executed[-1][1][-1], "501", "the default limit is 500")

    async def test_names_may_contain_tabs_and_unicode(self) -> None:
        listing = await self.list("f\t5\t1700000000.0\tweird\tname\u00e9\nf\t5\t1700000000.0\t\u65e5\u672c.txt")
        self.assertEqual([e.name for e in listing.entries], ["weird\tname\u00e9", "\u65e5\u672c.txt"])

    async def test_malformed_lines_are_skipped_and_bad_numbers_become_none(self) -> None:
        listing = await self.list("garbage\nf\t12\n\nf\tNaN\tnot-a-time\tok.txt\nf\t-5\t1700000000.0\tneg")
        by_name = {e.name: e for e in listing.entries}
        self.assertEqual(set(by_name), {"ok.txt", "neg"})
        self.assertEqual((by_name["ok.txt"].size, by_name["ok.txt"].modified), (None, None))
        self.assertIsNone(by_name["neg"].size)

    async def test_an_empty_directory(self) -> None:
        listing = await self.list("")
        self.assertEqual((listing.entries, listing.truncated), ([], False))

    async def test_failures_surface_the_guests_message(self) -> None:
        self.guest.execute_replies = [reply(stderr="Not a directory: /etc/passwd", returncode=3)]
        with self.assertRaisesRegex(GuestFileError, "Not a directory"):
            await self.service.list_dir(VM, "/etc/passwd")
        self.guest.execute_replies = [reply(returncode=3)]
        with self.assertRaisesRegex(GuestFileError, "could not list /etc/passwd"):
            await self.service.list_dir(VM, "/etc/passwd")

    async def test_admin_is_forwarded(self) -> None:
        await self.service.list_dir(VM, "/root", admin=True)
        self.assertTrue(self.guest.executed[0][2]["admin"])

    async def test_hostile_paths_are_arguments(self) -> None:
        hostile = "/tmp/$(id) 'x' \"y\""
        await self.service.list_dir(VM, hostile)
        self.assertEqual(self.guest.executed[0][1][4], hostile)

    async def test_describe_listing_is_a_plain_dict(self) -> None:
        listing = await self.list("f\t1\t1700000000.0\ta")
        described = describe_listing(listing)
        self.assertEqual(described["entries"][0], {"name": "a", "type": "file", "size": 1, "modified": "2023-11-14T22:13:20Z"})
        json.dumps(described)


class ListDirMacosTests(FileServiceTestCase):
    family = "macos"

    async def test_parses_the_stat_format(self) -> None:
        stdout = "\n".join(
            [
                "Regular File\t1234\t1700000000\tnotes.txt",
                "Directory\t96\t1700000100\tProjects",
                "Symbolic Link\t8\t1700000200\tlatest",
                "Socket\t0\t1700000300\tagent.sock",
                "Fifo File\t0\t1700000400\tpipe",
            ]
        )
        self.guest.execute_replies = [reply(stdout)]
        listing = await self.service.list_dir(VM, "/Users/me", limit=20)
        self.assertEqual(
            [(e.name, e.type, e.size, e.modified) for e in listing.entries],
            [
                ("notes.txt", "file", 1234, "2023-11-14T22:13:20Z"),
                ("Projects", "dir", 96, "2023-11-14T22:15:00Z"),
                ("latest", "link", 8, "2023-11-14T22:16:40Z"),
                ("agent.sock", "other", 0, "2023-11-14T22:18:20Z"),
                ("pipe", "other", 0, "2023-11-14T22:20:00Z"),
            ],
        )
        command = self.guest.executed[0][1]
        self.assertEqual(command, ["sh", "-c", files._LIST_MACOS, "pmcp-ls", "/Users/me", "21"])
        self.assertNotEqual(files._LIST_MACOS, files._LIST_LINUX)

    async def test_linux_type_letters_are_not_misread_as_macos_types(self) -> None:
        self.guest.execute_replies = [reply("d\t1\t1700000000\tx")]
        listing = await self.service.list_dir(VM, "/")
        self.assertEqual(listing.entries[0].type, "other")


class ListDirWindowsTests(FileServiceTestCase):
    family = "windows"

    async def test_parses_the_json_array(self) -> None:
        items = [
            {"n": "report.docx", "d": False, "l": False, "s": 20480, "m": "2024-01-02T03:04:05.0000000Z"},
            {"n": "Projects", "d": True, "l": False, "s": None, "m": "2024-01-03T00:00:00.0000000Z"},
            {"n": "junction", "d": True, "l": True, "s": None, "m": "2024-01-04T00:00:00.0000000Z"},
            {"n": "symlink.txt", "d": False, "l": True, "s": 12, "m": None},
        ]
        self.guest.shell_replies = [reply(json.dumps(items))]
        listing = await self.service.list_dir(VM, r"C:\Users\me\it's", limit=50)
        self.assertEqual(
            [(e.name, e.type, e.size, e.modified) for e in listing.entries],
            [
                ("report.docx", "file", 20480, "2024-01-02T03:04:05.0000000Z"),
                ("Projects", "dir", None, "2024-01-03T00:00:00.0000000Z"),
                ("junction", "link", None, "2024-01-04T00:00:00.0000000Z"),
                ("symlink.txt", "link", 12, None),
            ],
        )
        self.assertEqual(self.guest.executed, [])
        _, script, kwargs = self.guest.shells[0]
        self.assertIn(r"-LiteralPath 'C:\Users\me\it''s'", script)
        self.assertIn("Select-Object -First 51", script)
        self.assertEqual(kwargs["output_limit"], 2_000_000)

    async def test_a_single_entry_arrives_as_an_object_not_an_array(self) -> None:
        self.guest.shell_replies = [reply(json.dumps({"n": "only.txt", "d": False, "l": False, "s": 1, "m": None}))]
        listing = await self.service.list_dir(VM, "C:\\x")
        self.assertEqual([e.name for e in listing.entries], ["only.txt"])

    async def test_an_empty_directory_prints_nothing(self) -> None:
        self.guest.shell_replies = [reply("")]
        listing = await self.service.list_dir(VM, "C:\\x")
        self.assertEqual((listing.entries, listing.truncated), ([], False))

    async def test_truncation(self) -> None:
        items = [{"n": f"f{i}", "d": False, "l": False, "s": 1, "m": None} for i in range(4)]
        self.guest.shell_replies = [reply(json.dumps(items))]
        listing = await self.service.list_dir(VM, "C:\\x", limit=3)
        self.assertTrue(listing.truncated)
        self.assertEqual(len(listing.entries), 3)

    async def test_failure(self) -> None:
        self.guest.shell_replies = [reply(stderr="Cannot find path 'C:\\nope'", returncode=1)]
        with self.assertRaisesRegex(GuestFileError, "Cannot find path"):
            await self.service.list_dir(VM, "C:\\nope")


# ================================================================================================
# outbox_target
# ================================================================================================


class OutboxTargetTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="pmcp-test-outbox-"))
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.outbox = self.root / "From VMs"
        env = mock.patch.dict(os.environ, {"PARALLELS_MCP_OUTBOX": str(self.outbox), "PARALLELS_MCP_HOME": str(self.root / "home")})
        env.start()
        self.addCleanup(env.stop)

    def same(self, left: Path, right: Path) -> bool:
        """Paths compare equal whether or not the temp dir is reached through a symlink (/var -> /private/var)."""

        return left.resolve() == right.resolve()

    def inside_outbox(self, target: Path) -> bool:
        return target.resolve().is_relative_to(self.outbox.resolve())

    def test_files_land_in_a_folder_per_vm(self) -> None:
        target = outbox_target("Ubuntu Dev", "/home/me/Documents/report.pdf")
        self.assertTrue(self.same(target, self.outbox / "Ubuntu Dev" / "report.pdf"), target)
        self.assertTrue(target.parent.is_dir(), "the folder is created, ready to receive the file")
        self.assertFalse(target.exists(), "the file itself is not created")

    def test_an_existing_file_is_never_overwritten(self) -> None:
        first = outbox_target("VM", "/tmp/report.pdf")
        first.write_bytes(b"one")
        second = outbox_target("VM", "/tmp/report.pdf")
        self.assertEqual(second.name, "report (2).pdf")
        second.write_bytes(b"two")
        third = outbox_target("VM", "/tmp/report.pdf")
        self.assertEqual(third.name, "report (3).pdf")
        self.assertEqual((first.read_bytes(), second.read_bytes()), (b"one", b"two"))

    def test_names_without_an_extension_or_with_several(self) -> None:
        for guest_path, expected in (("/tmp/notes", "notes (2)"), ("/tmp/archive.tar.gz", "archive.tar (2).gz")):
            with self.subTest(path=guest_path):
                outbox_target("VM", guest_path).write_bytes(b"x")
                self.assertEqual(outbox_target("VM", guest_path).name, expected)

    def test_dot_files_are_never_overwritten_either(self) -> None:
        first = outbox_target("VM", "/home/me/.bashrc")
        first.write_bytes(b"original")
        second = outbox_target("VM", "/home/me/.bashrc")
        self.assertNotEqual(first, second)
        self.assertEqual(first.read_bytes(), b"original")
        self.assertFalse(second.exists())

    def test_each_vm_has_its_own_namespace(self) -> None:
        outbox_target("One", "/tmp/a.txt").write_bytes(b"x")
        self.assertEqual(outbox_target("Two", "/tmp/a.txt").name, "a.txt")

    def test_windows_and_posix_guest_paths_give_the_file_name(self) -> None:
        cases = {
            r"C:\Users\me\Desktop\file.txt": "file.txt",
            "C:/Users/me/file.txt": "file.txt",
            "/home/me/dir/": "dir",
            "/home/me/dir///": "dir",
            "relative.txt": "relative.txt",
            r"\\Mac\Home\Downloads\x.zip": "x.zip",
        }
        for guest_path, expected in cases.items():
            with self.subTest(path=guest_path):
                self.assertEqual(outbox_target("VM", guest_path).name, expected)

    def test_degenerate_guest_paths_still_get_a_name(self) -> None:
        for guest_path in ("/", "", "\\", "///", "/tmp/.", "/tmp/..", "..", "."):
            with self.subTest(path=guest_path):
                self.assertEqual(outbox_target("VM", guest_path).name, "file")

    def test_characters_that_are_unsafe_in_file_names_are_replaced(self) -> None:
        self.assertEqual(outbox_target("VM", "/tmp/a:b.txt").name, "a_b.txt")
        self.assertEqual(outbox_target("VM", "/tmp/nul\0byte.txt").name, "nul_byte.txt")

    def test_vm_names_are_made_safe_for_a_folder(self) -> None:
        cases = {
            "My VM / Test:1": "My VM _ Test_1",
            "Windows 11 (ARM)": "Windows 11 _ARM_",
            "B\u00fcro-VM": "B\u00fcro-VM",
            "a\\b": "a_b",
        }
        for vm_name, folder in cases.items():
            with self.subTest(vm=vm_name):
                self.assertEqual(outbox_target(vm_name, "/tmp/x.txt").parent.name, folder)

    def test_blank_and_dot_vm_names_fall_back_to_vm(self) -> None:
        for vm_name in ("", "   ", ".", "..", " .. ", " . "):
            with self.subTest(vm=repr(vm_name)):
                self.assertEqual(outbox_target(vm_name, "/tmp/x.txt").parent.name, "VM")

    def test_the_result_stays_inside_the_outbox_for_hostile_names(self) -> None:
        for vm_name in ("Ubuntu", "a/b", "...", "x/../y", "/etc", "../../etc", "..\\..\\x", "..", ".", "~", "$HOME"):
            for guest_path in ("/tmp/a.txt", "/tmp/../../etc/passwd", "/tmp/..", "C:\\..\\..\\x", "../../x", "/"):
                with self.subTest(vm=vm_name, path=guest_path):
                    target = outbox_target(vm_name, guest_path)
                    self.assertTrue(self.inside_outbox(target), target)
                    self.assertTrue(self.same(target.parent.parent, self.outbox), "one folder per VM, directly in the outbox")

    def test_a_vm_named_dot_dot_cannot_escape_the_outbox(self) -> None:
        # Fixed: "." was a permitted character, so a VM called ".." wrote into the outbox's parent directory.
        target = outbox_target("..", "/tmp/escape.txt")
        self.assertTrue(self.inside_outbox(target), target)
        self.assertFalse((self.root / "escape.txt").exists())

    def test_the_outbox_defaults_to_downloads_from_vms(self) -> None:
        home = self.root / "fakehome"
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("PARALLELS_MCP_OUTBOX", None)
            with mock.patch.object(Path, "home", return_value=home):
                target = outbox_target("VM", "/tmp/x.txt")
        self.assertTrue(self.same(target, home / "Downloads" / "From VMs" / "VM" / "x.txt"), target)


class ListScriptTests(unittest.TestCase):
    def run_script(self, path: str) -> tuple[int, str]:
        import subprocess

        done = subprocess.run(
            ["/bin/sh", "-c", files._LIST_LINUX, "pmcp-ls", path, "11"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        return done.returncode, done.stderr.strip()

    def test_a_missing_path_is_not_called_a_directory(self) -> None:
        code, err = self.run_script("/no/such/pmcp-listing")
        self.assertEqual(code, 2)
        self.assertIn("No such file or directory", err)
        self.assertNotIn("Not a directory", err)

    def test_a_file_is_not_a_directory_and_an_unreadable_directory_says_who(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            file = Path(tmp) / "notes"
            file.write_text("x", encoding="utf-8")
            code, err = self.run_script(str(file))
            self.assertEqual(code, 3)
            self.assertIn("Not a directory", err)
            if os.geteuid() == 0:
                self.assertIn("Permission denied as $(id -un); pass admin=true", files._LIST_LINUX)
                return
            secret = Path(tmp) / "secret"
            secret.mkdir()
            secret.chmod(0)
            try:
                code, err = self.run_script(str(secret))
            finally:
                secret.chmod(0o700)
            self.assertEqual(code, 13)
            self.assertIn("Permission denied", err)
            self.assertIn("admin=true", err)


if __name__ == "__main__":
    unittest.main()
