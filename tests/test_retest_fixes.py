"""Fixes from the 2026-10-20 re-test of the live tools."""

import asyncio
import os
import shutil
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from parallels_mcp import notes
from parallels_mcp.computer import bmp_frame_stats
from parallels_mcp.desktop import DesktopError, _file_name
from parallels_mcp.files import _READ_POSIX
from parallels_mcp.jobs import _batch_windows
from parallels_mcp.lifecycle import VmLifecycle, guest_booted
from parallels_mcp.limits import byte_count, join_note
from parallels_mcp.server import _step_error
from parallels_mcp.snapshots import _clean_message
from parallels_mcp.vm import parse_boot_uptime
from tests.test_jobs import FakeGuest, JobTestCase, UUID, powershell_problems
from tests.test_lifecycle import UUID as LIFE_UUID


class LimitWordingTests(unittest.TestCase):
    def test_one_byte_is_singular_and_notes_keep_a_space(self) -> None:
        self.assertEqual(byte_count(1), "1 byte")
        self.assertEqual(byte_count(2), "2 bytes")
        self.assertEqual(join_note("Copied.", "Clamped the timeout to 50s."), "Copied. Clamped the timeout to 50s.")


class ReadyProbeTests(unittest.TestCase):
    def test_the_word_ready_is_not_enough(self) -> None:
        self.assertFalse(guest_booted("ready", "vmbridge-abcd"))
        self.assertFalse(guest_booted("vmbridge-abcd", "vmbridge-abcd"))
        self.assertTrue(guest_booted("vmbridge-abcd\n12\n", "vmbridge-abcd"))

    def test_boot_uptime_uses_the_last_number(self) -> None:
        self.assertEqual(parse_boot_uptime("56\n"), 56)
        self.assertIsNone(parse_boot_uptime("nope"))


class ReadPermissionTests(unittest.TestCase):
    def test_an_unsearchable_parent_is_permission_denied(self) -> None:
        self.assertLess(_READ_POSIX.index("dirname"), _READ_POSIX.index('[ ! -e "$f" ]'))
        if os.geteuid() == 0:
            return
        root = Path(tempfile.mkdtemp(prefix="pmcp-read-"))
        self.addCleanup(lambda: (os.chmod(root / "hidden", 0o755), shutil.rmtree(root, ignore_errors=True)))
        hidden = root / "hidden"
        hidden.mkdir()
        target = hidden / "secret.txt"
        target.write_text("present", encoding="utf-8")
        os.chmod(hidden, 0)
        import subprocess

        done = subprocess.run(["sh", "-c", _READ_POSIX, "pmcp-read", str(target), "0", "20"], capture_output=True, text=True)
        self.assertEqual(done.returncode, 13, done.stderr)
        self.assertIn("Permission denied", done.stderr)
        self.assertNotIn("No such file", done.stderr)


class NotesDeleteTests(unittest.TestCase):
    def setUp(self) -> None:
        self.home = tempfile.mkdtemp(prefix="pmcp-notes-")
        self.addCleanup(shutil.rmtree, self.home, ignore_errors=True)
        self._env = unittest.mock.patch.dict(os.environ, {"PARALLELS_MCP_HOME": self.home})
        self._env.start()
        self.addCleanup(self._env.stop)

    def test_one_note_can_be_deleted_by_id_or_timestamp(self) -> None:
        uuid = "11111111-1111-1111-1111-111111111111"
        first = notes.add_note(uuid, "keep me")
        second = notes.add_note(uuid, "drop me")
        self.assertTrue(first["id"].startswith("note-"))
        removed = notes.delete_note(uuid, second["id"])
        self.assertEqual(removed["text"], "drop me")
        self.assertEqual([item["text"] for item in notes.read_notes(uuid)], ["keep me"])
        legacy = notes._path(uuid)
        legacy.write_text('{"ts":"2020-01-01T00:00:00Z","author":"a","kind":"note","text":"old"}\n', encoding="utf-8")
        notes.delete_note(uuid, "2020-01-01T00:00:00Z")
        self.assertEqual(notes.read_notes(uuid), [])


class JobBoundTests(JobTestCase):
    async def test_a_slow_guest_does_not_block_the_list(self) -> None:
        self.write_registry("job-slow1")
        self.write_registry("job-slow2")

        async def hang(*_args: Any, **_kwargs: Any):
            await asyncio.sleep(30)
            return reply("running")

        self.guest.execute = hang  # type: ignore[method-assign]
        started = time.monotonic()
        page = await self.service.summarize(UUID, budget_s=1.2)
        self.assertLess(time.monotonic() - started, 5)
        self.assertTrue(page["partial"])
        self.assertEqual({job.state for job in page["jobs"]}, {"unknown"})

    async def test_a_finished_command_is_inline_and_a_long_one_is_handed_off(self) -> None:
        self.guest.state = "exited 0"
        self.guest.output = b"hi\n"
        done = await self.service.run_bounded(UUID, "echo hi", timeout_s=5, handoff_after_s=1, poll_s=0.01)
        self.assertEqual((done["ok"], done["returncode"], done["background"]), (True, 0, False))
        self.assertIn("hi", done["stdout"])
        self.assertEqual(list(self.home.rglob("job-*.json")), [])

        self.guest.state = "running"
        handed = await self.service.run_bounded(UUID, "sleep 90", timeout_s=90, handoff_after_s=0.05, poll_s=0.01)
        self.assertTrue(handed["background"])
        self.assertIn("still running", handed["note"])
        self.assertTrue((self.service.get(handed["job"]["id"])).id)

        stopped = await self.service.run_bounded(UUID, "sleep 5", timeout_s=0.05, handoff_after_s=45, poll_s=0.01)
        self.assertFalse(stopped["ok"])
        self.assertIn("background=true", stopped["stderr"])

    async def test_prune_can_remove_one_id_and_keeps_a_running_job(self) -> None:
        old = self.write_registry("job-old", started_at="2020-01-01T00:00:00Z")
        running = self.write_registry("job-run", started_at="2020-01-01T00:00:00Z")
        self.guest.state_for[old.guest_dir] = "exited 0"
        self.guest.state_for[running.guest_dir] = "running"
        result = await self.service.prune(job_ids=["job-old", "job-run", "job-missing"])
        self.assertEqual(result["removed"], ["job-old"])
        self.assertEqual(result["kept"], ["job-run"])
        self.assertEqual(result["missing"], ["job-missing"])

    def test_the_windows_batch_script_is_powershell_5(self) -> None:
        script = _batch_windows([r"C:\ProgramData\VMBridge\jobs\job-aaaa1111"])
        self.assertEqual(powershell_problems(script), [])


class ResumeTests(unittest.IsolatedAsyncioTestCase):
    async def test_resume_names_the_state(self) -> None:
        class Vms:
            def __init__(self, state: str) -> None:
                self._state = state

            async def resolve(self, vm: str) -> str:
                return LIFE_UUID

            async def status(self, vm: str) -> Any:
                return SimpleNamespace(status=self._state, name="Ubuntu", os="ubuntu", ip_addresses=["10.211.55.4"], ip_address="10.211.55.4")

        running = VmLifecycle(Vms("running"), FakeGuest())  # type: ignore[arg-type]
        result = await running.resume("Ubuntu")
        self.assertIn("already running", result.message)
        self.assertEqual(result.ip_address, "10.211.55.4")
        stopped = VmLifecycle(Vms("stopped"), FakeGuest())  # type: ignore[arg-type]
        with self.assertRaisesRegex(RuntimeError, "use vm_start"):
            await stopped.resume("Ubuntu")


class ScreenAndCopyTests(unittest.TestCase):
    def test_a_text_console_is_not_a_blank_display(self) -> None:
        import struct

        width, height, bpp = 2, 1, 24
        stride = (width * bpp // 8 + 3) & ~3
        pixels = bytes([0, 0, 0, 0, 200, 200, 200]) + bytes(stride - 6)
        header = struct.pack("<2sIHHIIiiHHIIIIII", b"BM", 54 + stride, 0, 0, 54, 40, width, height, 1, bpp, 0, stride, 0, 0, 0, 0)
        fraction, bright = bmp_frame_stats(header + pixels)
        self.assertGreater(fraction, 0.4)
        self.assertTrue(bright)

    def test_an_empty_file_name_says_it_is_empty(self) -> None:
        with self.assertRaises(DesktopError) as caught:
            _file_name("")
        self.assertIn("must not be empty", str(caught.exception))
        self.assertNotIn("at most", str(caught.exception))

    def test_a_step_error_does_not_end_with_two_periods(self) -> None:
        self.assertEqual(_step_error(1, "click", RuntimeError("It failed."), []), "Step 1 (click) failed: It failed. Completed before it: nothing.")

    def test_snapshot_messages_drop_carriage_returns(self) -> None:
        self.assertEqual(_clean_message("saved\r\nname", "fallback"), "saved name")


class SchemaTests(unittest.TestCase):
    def test_accepted_parameters_are_in_the_tool_schema(self) -> None:
        import inspect

        from parallels_mcp import server as server_mod
        from parallels_mcp.server import mcp

        tools = {tool.name: tool for tool in asyncio.run(mcp.list_tools())}
        missing = []
        for name, tool in tools.items():
            fn = getattr(server_mod, name, None)
            if fn is None:
                continue
            while hasattr(fn, "__wrapped__"):
                fn = fn.__wrapped__
            props = set((tool.input_schema or {}).get("properties") or {})
            for param in inspect.signature(fn).parameters:
                if param in {"ctx", "consent", "approval"}:
                    continue
                if param not in props:
                    missing.append(f"{name}.{param}")
        self.assertEqual(missing, [])
        self.assertTrue(tools["vm_install_tools"].input_schema["properties"]["force"].get("description"))
        self.assertTrue(tools["vm_wait"].input_schema["properties"]["until_window"].get("description"))
        self.assertIn("copy_id", tools["vm_copy_from_guest"].input_schema["properties"])
        self.assertIn("delete", tools["agent_notes"].input_schema["properties"])
        self.assertIn("job_id", tools["vm_job_prune"].input_schema["properties"])


class VersionTests(unittest.TestCase):
    def test_version_label_includes_a_commit_when_git_knows_one(self) -> None:
        from parallels_mcp import __version__, version_label

        label = version_label()
        self.assertTrue(label == __version__ or label.startswith(f"{__version__} ("))
