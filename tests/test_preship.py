"""Regressions from the third pre-ship retest (R1–R10 and the wording nits)."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock
from types import SimpleNamespace
from typing import Any
from unittest import mock

from parallels_mcp.desktop import NO_DESKTOP_HINT, explain_windows_failure
from parallels_mcp.clipboard import explain_clipboard_failure
from parallels_mcp.files import outbox_target
from parallels_mcp.gate import AuditSpan, Target
from parallels_mcp.guest import TOOLS_INSTALLING_MESSAGE, GuestExecResult, GuestService, GuestSession
from parallels_mcp.jobs import JobInfo, _job_dir_ok, _unknown_note
from parallels_mcp.lifecycle import VmLifecycle, VmOperationResult
from parallels_mcp.limits import BACKGROUND_COPY_LIMIT_S, background_copy_timeout, join_note, outcome_error
from parallels_mcp.policy import MAC
from parallels_mcp.prl import BinaryCommandResult, CommandResult, run_argv_binary
from parallels_mcp.systems import _macos_notes
from parallels_mcp.transfer import _posix_extract, _posix_mkdir
from parallels_mcp.vm import VmService

from tests.test_jobs import UUID as JOB_UUID
from tests.test_jobs import JobTestCase
from tests.isolation_home import default_vm_home, make_vm_home
from tests.test_transfer import FakeBinaryRunner, FakeGuestRunner, FakeJsonRunner

UUID = "11111111-1111-1111-1111-111111111111"


class Discovery:
    def __init__(self, *, tools: str = "installed", status: str = "running") -> None:
        self.tools = tools
        self.status = status

    async def __call__(self, *args: str, timeout: float) -> list[dict[str, Any]]:
        row = {
            "uuid": UUID,
            "name": "Ubuntu",
            "status": self.status,
            "OS": "ubuntu",
            "GuestTools": {"state": self.tools},
            "Home": default_vm_home(),
        }
        if args[:3] == ("list", "-a", "-j"):
            return [row]
        if args[:3] == ("list", "-i", "-j"):
            return [row]
        raise AssertionError(args)


def _service(discovery: Discovery, runner) -> GuestService:
    return GuestService(VmService(discovery), runner)


class InstallFlagTests(unittest.IsolatedAsyncioTestCase):
    async def test_the_flag_does_not_refuse_before_the_exec_and_a_success_clears_it(self) -> None:
        calls: list[tuple[str, ...]] = []

        async def runner(*args: str, timeout: float, stdin=None) -> CommandResult:
            calls.append(args)
            if len(calls) == 1:
                return CommandResult(args=args, returncode=1, stdout="", stderr="Unable to open new session")
            return CommandResult(args=args, returncode=0, stdout="ok\n", stderr="")

        discovery = Discovery()
        service = _service(discovery, runner)
        service.note_tools_install(UUID)
        with self.assertRaises(RuntimeError) as caught:
            await service.execute("Ubuntu", ["true"], admin=True, retries=0)
        self.assertIn("wait for vm_wait_ready", str(caught.exception))
        self.assertNotIn("vm_status shows installed", str(caught.exception))
        self.assertEqual(calls[0][0], "exec")
        self.assertTrue(service.tools_install_pending(UUID))

        await service.execute("Ubuntu", ["true"], admin=True, retries=0)
        # The old Tools stay up for the installer window. One success does not clear the flag.
        self.assertTrue(service.tools_install_pending(UUID))
        service._install_watch[UUID]["started"] = __import__("time").monotonic() - 50
        await service.execute("Ubuntu", ["true"], admin=True, retries=0)
        self.assertFalse(service.tools_install_pending(UUID))

    async def test_prlctl_installing_still_refuses_before_the_exec_unless_bypassed(self) -> None:
        calls: list[tuple[str, ...]] = []

        async def runner(*args: str, timeout: float, stdin=None) -> CommandResult:
            calls.append(args)
            return CommandResult(args=args, returncode=1, stdout="", stderr="Unable to open new session")

        service = _service(Discovery(tools="installing"), runner)
        with self.assertRaisesRegex(RuntimeError, "wait for vm_wait_ready"):
            await service.execute("Ubuntu", ["true"], admin=True, retries=0)
        self.assertEqual(calls, [])

        service.note_tools_install(UUID)
        with self.assertRaisesRegex(RuntimeError, "wait for vm_wait_ready"):
            await service.execute("Ubuntu", ["true"], admin=True, retries=0, bypass_tools_install=True)
        self.assertEqual(calls[0][0], "exec")

    async def test_a_paused_vm_is_refused_before_any_exec(self) -> None:
        calls: list[tuple[str, ...]] = []

        async def runner(*args: str, timeout: float, stdin=None) -> CommandResult:
            calls.append(args)
            return CommandResult(args=args, returncode=0, stdout="", stderr="")

        service = _service(Discovery(status="paused"), runner)
        with self.assertRaisesRegex(RuntimeError, "not running"):
            await service.execute("Ubuntu", ["true"], admin=True, retries=0)
        self.assertEqual(calls, [])


class JobStateCheckTests(unittest.IsolatedAsyncioTestCase):
    async def test_start_and_run_bounded_check_state_before_the_session_lookup(self) -> None:
        from parallels_mcp.jobs import JobService

        class Guest:
            def __init__(self) -> None:
                self.vms = self
                self.session_calls = 0

            async def resolve(self, vm: str) -> str:
                return UUID

            async def _require_commandable(self, uuid: str) -> None:
                raise RuntimeError("The VM is not running (it is paused). Start or resume it first with vm_resume.")

            async def session(self, vm: str, *, fresh: bool = False) -> None:
                self.session_calls += 1
                raise AssertionError("session lookup")

        guest = Guest()
        service = JobService(guest, None)  # type: ignore[arg-type]
        with self.assertRaisesRegex(RuntimeError, "paused"):
            await service.start("Ubuntu", "echo hi")
        with self.assertRaisesRegex(RuntimeError, "paused"):
            await service.run_bounded("Ubuntu", "echo hi", timeout_s=1)
        self.assertEqual(guest.session_calls, 0)


class GuestFolderTests(JobTestCase):
    def _rms(self) -> list[list[str]]:
        return [command for _vm, command, _kwargs in self.guest.executed if command and command[0] == "rm"]

    async def test_an_inline_result_deletes_only_the_job_folder(self) -> None:
        self.guest.state = "exited 0"
        self.guest.output = b"hi\n"
        done = await self.service.run_bounded(JOB_UUID, "echo hi", timeout_s=5, handoff_after_s=1, poll_s=0.01)
        self.assertIn("hi", done["stdout"])
        removed = self._rms()
        self.assertEqual(len(removed), 1)
        self.assertIn("/.cache/pmcp-jobs/job-", removed[0][-1])

        self.guest.executed.clear()
        self.guest.state = "running"
        handed = await self.service.run_bounded(JOB_UUID, "sleep 90", timeout_s=90, handoff_after_s=0.05, poll_s=0.01)
        self.assertTrue(handed["background"])
        self.assertEqual(self._rms(), [])

        stopped = await self.service.run_bounded(JOB_UUID, "sleep 5", timeout_s=0.05, handoff_after_s=45, poll_s=0.01)
        self.assertFalse(stopped["ok"])
        self.assertEqual(len(self._rms()), 1)

    async def test_a_folder_this_service_did_not_create_is_left_alone(self) -> None:
        info = JobInfo(
            id="job-abcd",
            vm="Ubuntu",
            uuid=JOB_UUID,
            command="echo",
            started_at="2026-01-01T00:00:00Z",
            guest_dir="/tmp/job-abcd",
            ran_as="dev",
        )
        await self.service._discard_guest(info)
        self.assertEqual(self._rms(), [])
        self.assertTrue(_job_dir_ok("/home/dev/.cache/pmcp-jobs/job-abcd"))
        self.assertFalse(_job_dir_ok("/tmp/job-abcd"))


class CopyTests(unittest.IsolatedAsyncioTestCase):
    async def test_a_poll_reports_progress_and_a_truncated_archive_is_retried(self) -> None:
        from parallels_mcp.transfer import FileTransferService

        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "sample.txt"
            src.write_text("hello transfer")
            started = asyncio.Event()
            release = asyncio.Event()

            class Slow(FakeBinaryRunner):
                async def __call__(self, *args: str, timeout: float, stdin: Any = None) -> BinaryCommandResult:
                    self.calls.append((args, stdin))
                    started.set()
                    await release.wait()
                    return BinaryCommandResult(args=("prlctl", *args), returncode=0, stdout_bytes=b"", stderr_bytes=b"")

            vms = VmService(FakeJsonRunner())
            service = FileTransferService(vms, GuestService(vms, FakeGuestRunner()), Slow())
            task = asyncio.create_task(
                service.copy_to_guest("Windows 11", src, r"C:\Temp\sample.txt", display_name="Windows 11")
            )
            await asyncio.wait_for(started.wait(), 5)
            copy_id = next(iter(service._copies))
            status = await service.copy_status(copy_id)
            self.assertEqual(status.vm, "Windows 11")
            self.assertTrue(status.source)
            self.assertEqual(status.destination, r"C:\Temp\sample.txt")
            self.assertGreater(status.bytes_done, 0)
            self.assertEqual(status.bytes, status.bytes_done)
            release.set()
            result = await task
            self.assertIn("Transferred", result.message)
            self.assertNotIn("Clamped", result.message)

    async def test_a_truncated_archive_is_retried_once_then_explained(self) -> None:
        from parallels_mcp.transfer import FileTransferService

        class Once:
            def __init__(self) -> None:
                self.n = 0

            async def __call__(self, *args: str, timeout: float, stdin: Any = None) -> BinaryCommandResult:
                self.n += 1
                if self.n == 1:
                    return BinaryCommandResult(
                        args=("prlctl", *args), returncode=2, stdout_bytes=b"", stderr_bytes=b"tar: Unexpected EOF in archive\n"
                    )
                return BinaryCommandResult(args=("prlctl", *args), returncode=0, stdout_bytes=b"", stderr_bytes=b"")

        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "sample.txt"
            src.write_bytes(b"abc")
            runner = FakeGuestRunner()
            binary = Once()
            vms = VmService(FakeJsonRunner())
            service = FileTransferService(vms, GuestService(vms, runner), binary)
            result = await service.copy_to_guest("Windows 11", src, r"C:\Temp\sample.txt")
            self.assertEqual(binary.n, 2)
            self.assertIn("Transferred", result.message)
            removed = " ".join(" ".join(call) for call in runner.calls)
            self.assertIn(".vmbridge-partial-", removed)

        class Always:
            def __init__(self) -> None:
                self.n = 0

            async def __call__(self, *args: str, timeout: float, stdin: Any = None) -> BinaryCommandResult:
                self.n += 1
                return BinaryCommandResult(
                    args=("prlctl", *args), returncode=2, stdout_bytes=b"", stderr_bytes=b"tar: Unexpected EOF in archive\n"
                )

        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "sample.txt"
            src.write_bytes(b"abc")
            runner = FakeGuestRunner()
            binary = Always()
            vms = VmService(FakeJsonRunner())
            service = FileTransferService(vms, GuestService(vms, runner), binary)
            with self.assertRaises(RuntimeError) as caught:
                await service.copy_to_guest("Windows 11", src, r"C:\Temp\sample.txt")
            self.assertIn("stopped early", str(caught.exception))
            self.assertIn("Nothing was left", str(caught.exception))
            self.assertNotIn("Unexpected EOF", str(caught.exception))
            self.assertEqual(binary.n, 2)
            script = " ".join(" ".join(call) for call in runner.calls)
            self.assertIn(".vmbridge-partial-", script)
            self.assertNotIn("Move-Item", script)

    def test_background_copies_are_not_cut_off_at_ten_minutes(self) -> None:
        self.assertEqual(background_copy_timeout(600), BACKGROUND_COPY_LIMIT_S)
        self.assertEqual(background_copy_timeout(601), 601.0)
        self.assertIn("umask 022", _posix_extract("/tmp/partial")[2])
        self.assertIn("tar", _posix_extract("/tmp/partial"))
        self.assertIn("umask 022", _posix_mkdir("/tmp/partial")[2])


class StreamTests(unittest.IsolatedAsyncioTestCase):
    async def test_stdin_is_streamed_from_a_file_in_chunks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "payload.bin"
            payload = b"x" * (1024 * 1024 + 32)
            path.write_bytes(payload)
            seen: list[int] = []
            result = await run_argv_binary(
                sys.executable,
                "-c",
                "import sys; sys.stdout.buffer.write(sys.stdin.buffer.read())",
                stdin_path=path,
                on_stdin=seen.append,
                timeout=30,
            )
            self.assertEqual(result.stdout_bytes, payload)
            self.assertEqual(sum(seen), len(payload))
            self.assertGreater(len(seen), 1)


class PowerLogTests(unittest.IsolatedAsyncioTestCase):
    async def test_a_failed_stop_is_logged_as_failed_and_does_not_clear_the_install(self) -> None:
        from parallels_mcp import server

        span = AuditSpan()

        class _Audit:
            async def __aenter__(self):
                return span

            async def __aexit__(self, *_exc: object) -> None:
                return None

        cleared: list[str] = []

        async def stop(uuid: str) -> VmOperationResult:
            return VmOperationResult(
                vm="Ubuntu", uuid=uuid, action="stop", message="The guest is still running after 40s.", ok=False
            )

        async def target(*_args: object, **_kwargs: object) -> Target:
            return Target(uuid=UUID, name="Ubuntu", scope=MAC, client="test")

        gate = SimpleNamespace(target=target, audit=lambda *_a, **_k: _Audit())
        guest = SimpleNamespace(clear_tools_install=cleared.append)
        native = SimpleNamespace(call=mock.AsyncMock())
        computer = SimpleNamespace(forget=lambda _uuid: None)
        with mock.patch.object(server, "S", SimpleNamespace(gate=gate, guest=guest, native=native, computer=computer)):
            result = await server._power(object(), "Ubuntu", "stop", stop)
        self.assertFalse(result.ok)
        self.assertFalse(span.ok)
        self.assertIn("still running", span.error or "")
        self.assertEqual(cleared, [])
        self.assertIn("still running", outcome_error(result) or "")

    async def test_vm_start_waits_inside_the_same_audit(self) -> None:
        from parallels_mcp import server

        order: list[str] = []
        span = AuditSpan()

        class _Audit:
            async def __aenter__(self):
                order.append("audit")
                return span

            async def __aexit__(self, *_exc: object) -> None:
                order.append("done")
                return None

        async def target(*_args: object, **_kwargs: object) -> Target:
            return Target(uuid=UUID, name="Ubuntu", scope=MAC, client="test")

        async def ensure(uuid: str) -> VmOperationResult:
            order.append("start")
            return VmOperationResult(vm=uuid, uuid=uuid, action="start", message="started", ok=True)

        async def wait(uuid: str, timeout: float, until_ip: bool = False) -> VmOperationResult:
            order.append("wait")
            return VmOperationResult(vm=uuid, uuid=uuid, action="wait_ready", message="Guest answered in 1.0s", ok=True)

        services = SimpleNamespace(
            gate=SimpleNamespace(target=target, audit=lambda *_a, **_k: _Audit()),
            lifecycle=SimpleNamespace(ensure_running=ensure, wait_ready=wait),
        )
        with mock.patch.object(server, "S", services):
            result = await server.vm_start(object(), vm="Ubuntu", wait=True, timeout_s=5)
        self.assertEqual(order, ["audit", "start", "wait", "done"])
        self.assertTrue(span.ok)
        self.assertIn("guest is ready", result.message)
        self.assertEqual(result.vm, "Ubuntu")


class LifecycleClearTests(unittest.IsolatedAsyncioTestCase):
    def _lifecycle(self, status: str):
        cleared: list[str] = []

        class Vms:
            async def resolve(self, vm: str) -> str:
                return UUID

            async def status(self, vm: str) -> Any:
                return SimpleNamespace(status=status, name="Ubuntu", os="ubuntu", ip_address=None, ip_addresses=[])

        class Guest:
            def __init__(self) -> None:
                self._sessions = {UUID: (0.0, None)}

            def clear_tools_install(self, uuid: str) -> None:
                cleared.append(uuid)

        calls: list[tuple[str, ...]] = []

        async def runner(*args: str, timeout: float) -> CommandResult:
            calls.append(args)
            return CommandResult(args=args, returncode=0, stdout="stopped", stderr="")

        guest = Guest()
        return VmLifecycle(Vms(), guest, runner), guest, cleared, calls  # type: ignore[arg-type]

    async def test_an_already_stopped_vm_is_named_and_the_flag_clears(self) -> None:
        lifecycle, _guest, cleared, calls = self._lifecycle("stopped")
        result = await lifecycle.stop(UUID)
        self.assertIn("already stopped", result.message)
        self.assertTrue(result.ok)
        self.assertEqual(calls, [])
        self.assertEqual(cleared, [UUID])

    async def test_restart_and_a_forced_stop_clear_the_flag_and_the_session(self) -> None:
        lifecycle, guest, cleared, calls = self._lifecycle("running")
        await lifecycle.restart(UUID)
        self.assertEqual(cleared, [UUID])
        self.assertNotIn(UUID, guest._sessions)
        guest._sessions[UUID] = (0.0, None)
        await lifecycle.stop(UUID, force=True)
        self.assertIn(("stop", UUID, "--kill"), calls)
        self.assertEqual(cleared, [UUID, UUID])


async def _unchanged_boot_uptime(status):
    """Skip guest uptime exec so these wording tests never resolve via prlctl."""

    return status


class WordingTests(unittest.IsolatedAsyncioTestCase):
    def test_notes_names_and_the_license_match_the_product(self) -> None:
        self.assertEqual(join_note("Copied", "Still going."), "Copied. Still going.")
        self.assertIn("vm_sign_in", NO_DESKTOP_HINT)
        result = GuestExecResult(
            vm="Ubuntu", uuid=UUID, command=["wmctrl"], returncode=1, ok=False, stdout="", stderr="no logged-in desktop session"
        )
        self.assertIn("vm_sign_in", explain_windows_failure(result, "failed"))
        self.assertIn("vm_sign_in", explain_clipboard_failure("no logged-in desktop session"))
        stopped = JobInfo(
            id="job-1", vm="U", uuid=UUID, command="x", started_at="t", guest_dir="/tmp", state="unknown",
            state_reason="The VM is not running (it is stopped)",
        )
        missing = stopped.model_copy(update={"state_reason": "job data no longer exists in the guest"})
        slow = stopped.model_copy(update={"state_reason": "the guest did not answer in time"})
        self.assertIn("not running", _unknown_note([stopped]) or "")
        self.assertIn("gone from the guest", _unknown_note([missing]) or "")
        self.assertIn("did not answer", _unknown_note([slow]) or "")
        self.assertNotIn("18 GB", _macos_notes("", None))
        self.assertIn("Setup Assistant", _macos_notes("", None))
        self.assertIn("About 25 GB", _macos_notes("", 26_637_307_067))

        root = Path(__file__).resolve().parents[1]
        license_text = root.joinpath("LICENSE").read_text(encoding="utf-8")
        trademark = (
            "Parallels is a registered trademark of Parallels International GmbH. "
            "VMBridge is not affiliated with or endorsed by Parallels."
        )
        self.assertNotIn("DRAFT", license_text)
        self.assertNotIn("draft", license_text.lower())
        project = root.joinpath("pyproject.toml").read_text(encoding="utf-8")
        self.assertNotIn('"vm' + 'pal"', project)
        self.assertNotIn('readme = "README.md"', project)
        self.assertNotIn("VM" + "PAL-PARITY", project)
        self.assertNotIn("TablePlus", project)
        self.assertIn("MIT License", license_text)
        self.assertIn("Copyright (c) 2026 Chadwick Labs", license_text)
        self.assertIn('license = "MIT"', project)
        notices = root.joinpath("THIRD_PARTY_NOTICES").read_text(encoding="utf-8")
        for package in (
            "annotated-types 0.8.0",
            "anyio 4.14.2",
            "attrs 26.1.0",
            "cffi 2.1.1",
            "click 8.4.2",
            "cryptography 50.0.0",
            "h11 0.16.0",
            "httpcore2 2.10.0",
            "httpx2 2.10.0",
            "idna 3.18",
            "jsonschema 4.26.0",
            "jsonschema-specifications 2025.9.1",
            "mcp 2.0.0",
            "mcp-types 2.0.0",
            "opentelemetry-api 1.44.0",
            "pip 26.2.2",
            "pycparser 3.0",
            "pydantic 2.13.4",
            "pydantic_core 2.46.4",
            "PyJWT 2.13.0",
            "python-multipart 0.0.32",
            "referencing 0.37.0",
            "rpds-py 2026.6.3",
            "sse-starlette 3.4.8",
            "starlette 1.6.0",
            "truststore 0.10.4",
            "typing-inspection 0.4.4",
            "typing_extensions 4.16.0",
            "uvicorn 0.52.3",
            "CPython 3.12",
            "PSF-2.0",
            "OpenSSL 4.0.1",
        ):
            self.assertIn(package, notices)
        self.assertNotIn("pip is a build tool and is not an application dependency, so it is omitted.", notices)
        self.assertIn("Permission is hereby granted", notices)
        self.assertIn("Apache License", notices)
        self.assertNotIn("VM" + "Pal", notices)
        self.assertNotIn("TablePlus", notices)
        resources = root / "macos" / "Sources" / "ParallelsProMCP" / "Resources"
        self.assertEqual((resources / "LICENSE.txt").read_bytes(), license_text.encode())
        self.assertEqual((resources / "THIRD_PARTY_NOTICES.txt").read_bytes(), notices.encode())
        self.assertEqual(
            (resources / "MIT-upstream.txt").read_bytes(),
            (root / "LICENSES" / "MIT-upstream").read_bytes(),
        )
        privacy = (resources / "PRIVACY.txt").read_text(encoding="utf-8")
        self.assertIn("support@vmbridge.app", privacy)
        self.assertIn(trademark, privacy)
        script = (root / "scripts" / "build-macos-app.sh").read_text(encoding="utf-8")
        self.assertIn('"$STAGE/Contents/Resources/LICENSE.txt"', script)
        self.assertIn('"$DIST_INFO/licenses/THIRD_PARTY_NOTICES"', script)
        self.assertIn("generate_third_party_notices.py", script)
        self.assertIn("compileall", script)
        self.assertIn("refuse_writable_bytecode", script)
        self.assertIn('PYTHONDONTWRITEBYTECODE=1', script)
        self.assertIn(trademark, (root / "README.md").read_text(encoding="utf-8"))
        brand = (root / "macos" / "Sources" / "ParallelsProMCP" / "App" / "Brand.swift").read_text(encoding="utf-8")
        about = (root / "macos" / "Sources" / "ParallelsProMCP" / "App" / "AppDelegate.swift").read_text(encoding="utf-8")
        settings = (root / "macos" / "Sources" / "ParallelsProMCP" / "Views" / "SettingsView.swift").read_text(encoding="utf-8")
        self.assertIn(trademark, brand)
        self.assertIn("Brand.trademarkNotice", about)
        self.assertIn("Acknowledgements and Legal", settings)
        self.assertIn("Chadwick Labs", settings)

        from parallels_mcp import version_label
        from parallels_mcp.server import mcp

        found = getattr(mcp, "version", None) or getattr(mcp._lowlevel_server, "version", None)
        self.assertEqual(found, version_label())
        self.assertTrue(str(found).startswith("1.1.0"))

    def test_a_missing_send_does_not_create_the_vm_folder(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            override = Path(tmp) / "outbox"
            with mock.patch.dict(os.environ, {"PARALLELS_MCP_OUTBOX": str(override)}):
                path = outbox_target("Ubuntu", "/tmp/missing.txt", create=False)
            self.assertFalse((override / "Ubuntu").exists())
            self.assertEqual(path.parent.name, "Ubuntu")

    async def test_hold_base64_resolution_and_a_failed_step_keep_their_words(self) -> None:
        from parallels_mcp import server

        messages: list[str] = []

        async def target(*_args: object, **_kwargs: object) -> Target:
            return Target(uuid=UUID, name="Ubuntu", scope=MAC, client="test")

        class _Audit:
            async def __aenter__(self):
                return AuditSpan()

            async def __aexit__(self, *_exc: object) -> None:
                return None

        async def hold(_uuid: str, keys: list[str], seconds: float) -> None:
            self.assertEqual(seconds, 0.5)

        async def reply(_target: Target, text: str, **_kwargs: object) -> SimpleNamespace:
            messages.append(text)
            return SimpleNamespace(text=text)

        services = SimpleNamespace(
            gate=SimpleNamespace(target=target, audit=lambda *_a, **_k: _Audit(), reply=reply),
            computer=SimpleNamespace(hold=hold),
        )
        with mock.patch.object(server, "S", services):
            await server.vm_key(object(), "shift", hold_seconds=0.5, screenshot=False)
        self.assertIn("Pressed shift", messages[0])
        self.assertIn("held it for 0.5s", messages[0])

        with mock.patch.object(server.S.gate, "target", target):
            with self.assertRaises(ValueError) as caught:
                await server.vm_write_file(object(), "/tmp/a.txt", "!!!!", encoding="base64")
        self.assertIn("not valid base64", str(caught.exception))
        self.assertIn("encoding=text", str(caught.exception))

    async def test_resolution_rechecks_a_black_display_and_a_failed_step_uses_that_grid(self) -> None:
        from parallels_mcp import server
        from parallels_mcp.computer import ComputerError, Geometry
        from parallels_mcp.server import Action

        sizes = [(1024, 768)] * 4 + [(1280, 800)]

        async def display_info(_uuid: str, fresh: bool = False) -> dict[str, int]:
            width, height = sizes.pop(0)
            return {"width": width, "height": height}

        moves: list[tuple[int, int]] = []

        async def frame_stats(_uuid: str) -> tuple[float, bool]:
            return 1.0, False

        async def move(_uuid: str, x: int, y: int) -> None:
            moves.append((x, y))

        async def status(_uuid: str) -> Any:
            return SimpleNamespace(status="running")

        async def native(*_args: object, **_kwargs: object) -> None:
            return None

        async def target(*_args: object, **_kwargs: object) -> Target:
            return Target(uuid=UUID, name="Ubuntu", scope=MAC, client="test")

        class _Audit:
            async def __aenter__(self):
                return AuditSpan()

            async def __aexit__(self, *_exc: object) -> None:
                return None

        async def sleep(_seconds: float) -> None:
            return None

        computer = SimpleNamespace(display_info=display_info, frame_stats=frame_stats, move=move, _grid={})
        with mock.patch.object(server.S, "computer", computer), mock.patch.object(server.S.vms, "status", status), mock.patch.object(
            server.S.gate, "target", target
        ), mock.patch.object(server.S.gate, "audit", lambda *_a, **_k: _Audit()), mock.patch.object(
            server.S.native, "call", native
        ), mock.patch.object(server.asyncio, "sleep", sleep):
            text = await server.vm_set_resolution(object(), 1280, 800, vm="Ubuntu")
        self.assertIn("1280", text)
        self.assertNotIn("signed-in desktop", text)
        self.assertTrue(moves)

        sizes[:] = [(1024, 768)] * 6
        moves.clear()
        with mock.patch.object(server.S, "computer", computer), mock.patch.object(server.S.vms, "status", status), mock.patch.object(
            server.S.gate, "target", target
        ), mock.patch.object(server.S.gate, "audit", lambda *_a, **_k: _Audit()), mock.patch.object(
            server.S.native, "call", native
        ), mock.patch.object(server.asyncio, "sleep", sleep):
            with self.assertRaises(RuntimeError) as caught:
                await server.vm_set_resolution(object(), 1280, 800, vm="Ubuntu")
        self.assertNotIn("signed-in desktop", str(caught.exception))
        self.assertIn("nudged", str(caught.exception))

        geometry = Geometry.fit(1024, 768, 512, 384)
        seen: dict[str, object] = {}

        async def geometry_of(_uuid: str, _max: object, agent_grid: bool = True) -> Geometry:
            return geometry

        async def click(*_args: object, **_kwargs: object) -> None:
            raise ComputerError(f"outside the {geometry.shot_width}×{geometry.shot_height} grid")

        async def reply(_target: Target, text: str, **kwargs: object) -> SimpleNamespace:
            seen["text"] = text
            seen["max_size"] = kwargs.get("max_size")
            result = SimpleNamespace(is_error=False)
            return result

        computer2 = SimpleNamespace(geometry=geometry_of, click=click)
        with mock.patch.object(server.S, "computer", computer2), mock.patch.object(server.S.vms, "status", status), mock.patch.object(
            server.S.gate, "target", target
        ), mock.patch.object(server.S.gate, "audit", lambda *_a, **_k: _Audit()), mock.patch.object(server.S.gate, "reply", reply):
            await server.vm_act(object(), [Action(action="click", x=10, y=10)], screenshot=True)
        self.assertEqual(seen["max_size"], (geometry.shot_width, geometry.shot_height))
        self.assertIn("512", str(seen["text"]))

    async def test_commands_are_unavailable_while_tools_are_installing(self) -> None:
        from parallels_mcp import server
        from parallels_mcp.vm import VmStatus

        status = VmStatus(
            uuid=UUID,
            name="Ubuntu",
            status="running",
            os="ubuntu",
            os_family="linux",
            guest_tools_state="installed",
            home_path=default_vm_home(),
        )
        sessions: list[object] = []

        async def target(*_args: object, **_kwargs: object) -> Target:
            return Target(uuid=UUID, name="Ubuntu", scope=MAC, client="test")

        async def vms_status(_uuid: str) -> VmStatus:
            return status

        async def display_info(_uuid: str, fresh: bool = False) -> dict[str, object]:
            return {"width": 800, "height": 600, "sliding_mouse": True, "dynamic_resolution": False}

        async def execute(*_args: object, **_kwargs: object) -> GuestExecResult:
            raise RuntimeError(TOOLS_INSTALLING_MESSAGE)

        async def session(*_args: object, **_kwargs: object) -> None:
            sessions.append(True)
            raise AssertionError("session")

        with mock.patch.object(server.S.gate, "target", target), mock.patch.object(server.S.vms, "status", vms_status), mock.patch.object(
            server.S.computer, "display_info", display_info
        ), mock.patch.object(server.S.guest, "tools_install_pending", lambda _uuid: True), mock.patch.object(
            server.S.guest, "execute", execute
        ), mock.patch.object(server.S.guest, "session", session):
            report = await server.agent_status(object(), vm="Ubuntu")
        self.assertFalse(report["commands"]["available"])
        self.assertIsNone(report["uptime_seconds"])
        self.assertTrue(any("wait for vm_wait_ready" in hint for hint in report["hints"]))
        self.assertEqual(sessions, [])

    async def test_agent_status_marks_commands_unavailable_when_isolated(self) -> None:
        from parallels_mcp import server
        from parallels_mcp.guest import ISOLATED_MESSAGE
        from parallels_mcp.vm import VmStatus

        with tempfile.TemporaryDirectory(prefix="vmb-iso-agst-") as home:
            Path(home, "config.pvs").write_text(
                "<ParallelsVirtualMachine><Settings><IsolatedVm>1</IsolatedVm></Settings></ParallelsVirtualMachine>",
                encoding="utf-8",
            )
            status = VmStatus(
                uuid=UUID,
                name="Ubuntu",
                status="running",
                os="ubuntu",
                os_family="linux",
                guest_tools_state="installed",
                home_path=home,
            )

            async def target(*_args: object, **_kwargs: object) -> Target:
                return Target(uuid=UUID, name="Ubuntu", scope=MAC, client="test")

            async def vms_status(_uuid: str) -> VmStatus:
                return status

            async def display_info(_uuid: str, fresh: bool = False) -> dict[str, object]:
                return {"width": 800, "height": 600, "sliding_mouse": True, "dynamic_resolution": False}

            async def session(*_args: object, **_kwargs: object) -> None:
                raise RuntimeError(ISOLATED_MESSAGE)

            with mock.patch.object(server.S.gate, "target", target), mock.patch.object(
                server.S.vms, "status", vms_status
            ), mock.patch.object(server.S.computer, "display_info", display_info), mock.patch.object(
                server.S.guest, "tools_install_pending", lambda _uuid: False
            ), mock.patch.object(server.S.guest, "session", session), mock.patch.object(
                server, "_with_boot_uptime", _unchanged_boot_uptime
            ):
                report = await server.agent_status(object(), vm="Ubuntu")
            self.assertFalse(report["commands"]["available"])
            joined = " ".join(report.get("hints") or [])
            self.assertIn("isolated", joined.lower())
            self.assertIn("vm_configure(isolate=false)", joined)

    async def test_agent_status_marks_commands_unavailable_when_isolation_is_unverified(self) -> None:
        from parallels_mcp import server
        from parallels_mcp.guest import ISOLATION_UNVERIFIED_MESSAGE
        from parallels_mcp.vm import VmStatus

        status = VmStatus(
            uuid=UUID,
            name="Ubuntu",
            status="running",
            os="ubuntu",
            os_family="linux",
            guest_tools_state="installed",
            home_path=None,
        )

        async def target(*_args: object, **_kwargs: object) -> Target:
            return Target(uuid=UUID, name="Ubuntu", scope=MAC, client="test")

        async def vms_status(_uuid: str) -> VmStatus:
            return status

        async def display_info(_uuid: str, fresh: bool = False) -> dict[str, object]:
            return {"width": 800, "height": 600, "sliding_mouse": True, "dynamic_resolution": False}

        async def session(*_args: object, **_kwargs: object) -> None:
            raise RuntimeError(ISOLATION_UNVERIFIED_MESSAGE)

        with mock.patch.object(server.S.gate, "target", target), mock.patch.object(
            server.S.vms, "status", vms_status
        ), mock.patch.object(server.S.computer, "display_info", display_info), mock.patch.object(
            server.S.guest, "tools_install_pending", lambda _uuid: False
        ), mock.patch.object(server.S.guest, "session", session), mock.patch.object(
            server, "_with_boot_uptime", _unchanged_boot_uptime
        ):
            report = await server.agent_status(object(), vm="Ubuntu")
        self.assertFalse(report["commands"]["available"])
        joined = " ".join(report.get("hints") or [])
        self.assertIn("could not verify", joined.lower())

    async def test_agent_status_hints_gdm_when_nobody_is_signed_in_on_linux(self) -> None:
        from parallels_mcp import server
        from parallels_mcp.vm import VmStatus

        status = VmStatus(
            uuid=UUID, name="Ubuntu", status="running", os="ubuntu", os_family="linux", guest_tools_state="installed"
        )
        guest_session = GuestSession(user="agent", uid=1000, home="/home/agent", signed_in=False)

        async def target(*_args: object, **_kwargs: object) -> Target:
            return Target(uuid=UUID, name="Ubuntu", scope=MAC, client="test")

        async def vms_status(_uuid: str) -> VmStatus:
            return status

        async def display_info(_uuid: str, fresh: bool = False) -> dict[str, object]:
            return {"width": 800, "height": 600, "sliding_mouse": True, "dynamic_resolution": False}

        async def session(*_args: object, **_kwargs: object) -> GuestSession:
            return guest_session

        async def no_layout(_uuid: str, _family: str) -> tuple[str | None, str | None]:
            return None, None

        with mock.patch.object(server.S.gate, "target", target), mock.patch.object(server.S.vms, "status", vms_status), mock.patch.object(
            server.S.computer, "display_info", display_info
        ), mock.patch.object(server.S.guest, "tools_install_pending", lambda _uuid: False), mock.patch.object(
            server.S.guest, "session", session
        ), mock.patch.object(server, "_with_boot_uptime", _unchanged_boot_uptime), mock.patch.object(
            server, "_guest_layout_and_name", no_layout
        ):
            report = await server.agent_status(object(), vm="Ubuntu")
        joined = " ".join(report.get("hints") or [])
        self.assertIn("GDM", joined)
        self.assertIn("vm_click", joined)

    async def _agent_status_tools_report(
        self,
        *,
        tools: str,
        home: str | None,
        pending: bool,
        unreadable: bool = False,
    ) -> dict[str, Any]:
        from parallels_mcp import server
        from parallels_mcp.vm import VmStatus

        status = VmStatus(
            uuid=UUID,
            name="Ubuntu",
            status="running",
            os="ubuntu",
            os_family="linux",
            guest_tools_state=tools,
            home_path=home,
        )

        async def target(*_args: object, **_kwargs: object) -> Target:
            return Target(uuid=UUID, name="Ubuntu", scope=MAC, client="test")

        async def vms_status(_uuid: str) -> VmStatus:
            return status

        async def display_info(_uuid: str, fresh: bool = False) -> dict[str, object]:
            return {"width": 800, "height": 600, "sliding_mouse": True, "dynamic_resolution": False}

        async def session(*_args: object, **_kwargs: object) -> None:
            raise AssertionError("session lookup must not supply the Tools or isolation hint")

        patches = (
            mock.patch.object(server.S.gate, "target", target),
            mock.patch.object(server.S.vms, "status", vms_status),
            mock.patch.object(server.S.computer, "display_info", display_info),
            mock.patch.object(server.S.guest, "tools_install_pending", lambda _uuid: pending),
            mock.patch.object(server.S.guest, "session", session),
            mock.patch.object(server, "_with_boot_uptime", _unchanged_boot_uptime),
        )
        if not unreadable:
            with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5]:
                return await server.agent_status(object(), vm="Ubuntu")

        real_read = Path.read_text

        def unreadable_config(self: Path, *args: object, **kwargs: object) -> str:
            if self.name == "config.pvs":
                raise OSError("Permission denied")
            return real_read(self, *args, **kwargs)

        with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5], mock.patch.object(
            Path, "read_text", unreadable_config
        ):
            return await server.agent_status(object(), vm="Ubuntu")

    async def test_unverified_isolation_outranks_tools_not_installed(self) -> None:
        from parallels_mcp.guest import ISOLATION_UNVERIFIED_MESSAGE

        home = default_vm_home()
        report = await self._agent_status_tools_report(tools="not_installed", home=home, pending=False, unreadable=True)
        self.assertFalse(report["commands"]["available"])
        self.assertEqual(report.get("hints"), [ISOLATION_UNVERIFIED_MESSAGE])

    async def test_unverified_isolation_outranks_tools_installing(self) -> None:
        from parallels_mcp.guest import ISOLATION_UNVERIFIED_MESSAGE

        home = default_vm_home()
        report = await self._agent_status_tools_report(tools="installing", home=home, pending=True, unreadable=True)
        self.assertFalse(report["commands"]["available"])
        self.assertEqual(report.get("hints"), [ISOLATION_UNVERIFIED_MESSAGE])
        self.assertNotIn("vm_wait_ready", ISOLATION_UNVERIFIED_MESSAGE)

    async def test_isolated_outranks_tools_not_installed(self) -> None:
        from parallels_mcp.guest import ISOLATED_STATUS_HINT

        report = await self._agent_status_tools_report(
            tools="not_installed", home=make_vm_home(isolated=1), pending=False
        )
        self.assertFalse(report["commands"]["available"])
        self.assertEqual(report.get("hints"), [ISOLATED_STATUS_HINT])
        self.assertNotIn("vm_install_tools", ISOLATED_STATUS_HINT)

    async def test_tools_missing_hint_stays_when_isolation_is_off(self) -> None:
        report = await self._agent_status_tools_report(
            tools="not_installed", home=default_vm_home(), pending=False
        )
        self.assertFalse(report["commands"]["available"])
        self.assertEqual(
            report.get("hints"),
            [
                "Parallels Tools is not installed, so vm_run/vm_exec/files/clipboard do not work yet. "
                "Use vm_install_tools, or drive the GUI with screenshots and input."
            ],
        )

    async def test_a_revert_clears_the_install_flag(self) -> None:
        from parallels_mcp import server
        from parallels_mcp.snapshots import SnapshotOperationResult

        cleared: list[str] = []

        async def target(*_args: object, **_kwargs: object) -> Target:
            return Target(uuid=UUID, name="Ubuntu", scope=MAC, client="test")

        async def revert(_uuid: str, snapshot: str | None = None) -> SnapshotOperationResult:
            return SnapshotOperationResult(vm=UUID, uuid=UUID, action="snapshot_revert", snapshot_id="snap-1", message="reverted")

        server.S.guest._sessions[UUID] = (0.0, None)
        with mock.patch.object(server.S.gate, "target", target), mock.patch.object(
            server.S.gate, "require_destructive_approval", lambda *_a, **_k: None
        ), mock.patch.object(server.S.snapshots, "revert", revert), mock.patch.object(
            server.S.native, "call", mock.AsyncMock()
        ), mock.patch.object(server.S.computer, "forget"), mock.patch.object(
            server.agent_notes_store, "add_note"
        ), mock.patch.object(server.S.guest, "clear_tools_install", cleared.append):
            await server.snapshot_revert(object(), confirm=True, vm="Ubuntu", snapshot="yesterday")
        self.assertEqual(cleared, [UUID])
        self.assertNotIn(UUID, server.S.guest._sessions)

    async def test_polling_a_copy_needs_only_its_id_and_does_not_mention_a_clamp(self) -> None:
        from parallels_mcp import server
        from parallels_mcp.transfer import FileTransferResult, _CopyRun

        seen: list[str] = []

        async def target(_ctx: object, vm: str | None, _cap: str, **_kwargs: object) -> Target:
            seen.append(vm or "")
            return Target(uuid=UUID, name="Ubuntu Dev", scope=MAC, client="test")

        run = _CopyRun(vm="Ubuntu", uuid=UUID, source="/src/a", destination="/guest/a", bytes_done=12, bytes_total=40)
        server.S.transfer._copies["copy-preship"] = run
        try:
            with mock.patch.object(server.S.gate, "target", target):
                result = await server.vm_copy_to_guest(object(), copy_id="copy-preship")
        finally:
            server.S.transfer._copies.pop("copy-preship", None)
        self.assertEqual(seen, [UUID])
        self.assertEqual(result.vm, "Ubuntu Dev")
        self.assertEqual(result.bytes_done, 12)
        self.assertEqual(result.source, "/src/a")
        self.assertNotIn("Clamped", result.message)

        async def finished(*_args: object, **_kwargs: object) -> FileTransferResult:
            return FileTransferResult(
                vm=UUID, uuid=UUID, source="/src/a", destination="/guest/a", bytes=4, message="Transferred 4 bytes"
            )

        with mock.patch.object(server.S.gate, "target", target), mock.patch.object(server.S.transfer, "copy_to_guest", finished):
            done = await server.vm_copy_to_guest(object(), host_path="/src/a", guest_path="/guest/a", vm="Ubuntu", timeout_s=600)
        self.assertEqual(done.vm, "Ubuntu Dev")
        self.assertNotIn("Clamped", done.message)


class FourthRetestTests(JobTestCase):
    def test_job_scripts_use_umask_022_for_the_detached_command(self) -> None:
        from parallels_mcp.jobs import _START_POSIX

        self.assertGreaterEqual(_START_POSIX.count("umask 022"), 2)
        self.assertIn("umask 022", _START_POSIX.split("runner=", 1)[1])

    async def test_a_failed_discard_keeps_the_mac_record_for_prune(self) -> None:
        self.guest.state = "exited 0"
        self.guest.output = b"hi\n"
        self.guest.rm_failures = 5
        done = await self.service.run_bounded(JOB_UUID, "echo hi", timeout_s=5, handoff_after_s=1, poll_s=0.01)
        self.assertTrue(done["ok"])
        self.assertIn("hi", done["stdout"])
        records = list(self.home.rglob("job-*.json"))
        self.assertEqual(len(records), 1)
        self.assertTrue(__import__("json").loads(records[0].read_text())["cleanup_pending"])
        self.assertGreaterEqual(len(self._rms()), 3)

    async def test_an_unreadable_result_is_not_reported_as_success(self) -> None:
        self.guest.state = "exited 0"
        self.guest.out_missing = True
        done = await self.service.run_bounded(JOB_UUID, "echo hi", timeout_s=5, handoff_after_s=1, poll_s=0.01)
        self.assertFalse(done["ok"])
        self.assertTrue(done["background"])
        self.assertIn("could not be read", done["note"])
        self.assertTrue(list(self.home.rglob("job-*.json")))
        self.assertEqual(self._rms(), [])

    async def test_a_short_command_can_return_from_the_start_script(self) -> None:
        from tests.test_jobs import reply

        self.guest.start_reply = reply("hi\nPMCP_INLINE\n0\n0\nPMCP_END\n")
        done = await self.service.run_bounded(JOB_UUID, "echo hi", timeout_s=5, handoff_after_s=1, poll_s=0.01)
        self.assertEqual((done["ok"], done["stdout"], done["background"]), (True, "hi", False))
        self.assertEqual(list(self.home.rglob("job-*.json")), [])
        self.assertEqual(len(self._rms()), 1)

    async def test_a_short_timeout_keeps_the_output_already_printed(self) -> None:
        self.guest.state = "running"
        self.guest.output = b"partial line\n"
        stopped = await self.service.run_bounded(JOB_UUID, "sleep 30", timeout_s=0.05, handoff_after_s=45, poll_s=0.01)
        self.assertFalse(stopped["ok"])
        self.assertIn("partial line", stopped["stdout"])

    async def test_a_checked_unknown_job_is_not_a_partial_list(self) -> None:
        self.write_registry("job-gone1")
        self.guest.state = "missing"
        page = await self.service.summarize(JOB_UUID, budget_s=5)
        self.assertFalse(page["partial"])
        self.assertEqual(page["jobs"][0].state, "unknown")

    def _rms(self) -> list[list[str]]:
        return [command for _vm, command, _kwargs in self.guest.executed if command and command[0] == "rm"]


class OutboxCreateTests(unittest.TestCase):
    def test_a_missing_source_does_not_create_the_outbox(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            with mock.patch.dict(os.environ, {}, clear=False), mock.patch.object(Path, "home", return_value=home):
                os.environ.pop("VMBRIDGE_OUTBOX", None)
                os.environ.pop("PARALLELS_MCP_OUTBOX", None)
                target = outbox_target("Ubuntu", "/no/such.txt", create=False)
            self.assertFalse((home / "Downloads" / "From VMs").exists())
            self.assertFalse(target.parent.exists())
            self.assertEqual(target.parent.name, "Ubuntu")


class CopyPipeTests(unittest.TestCase):
    def test_a_broken_pipe_uses_the_short_message(self) -> None:
        from parallels_mcp.transfer import _COPY_STOPPED_EARLY, _copy_stopped_early

        self.assertTrue(_copy_stopped_early(BrokenPipeError()))
        self.assertTrue(_copy_stopped_early(OSError(32, "Broken pipe")))
        self.assertIn("Nothing was left at the destination", _COPY_STOPPED_EARLY)


class InstallWindowTests(unittest.IsolatedAsyncioTestCase):
    async def test_the_same_boot_does_not_settle_until_the_window_passes(self) -> None:
        import time

        async def runner(*_args: str, timeout: float, stdin=None) -> CommandResult:
            return CommandResult(args=_args, returncode=0, stdout="ok\n", stderr="")

        service = _service(Discovery(), runner)
        boot = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
        service.note_tools_install(UUID, boot_uptime=1000, boot_id=boot)
        service.observe_boot(UUID, uptime=1020, boot_id=boot)
        self.assertFalse(service.install_settled(UUID))
        self.assertTrue(service.tools_install_pending(UUID))
        service.observe_boot(UUID, uptime=4, boot_id="11111111-2222-3333-4444-555555555555")
        self.assertTrue(service.install_settled(UUID))
        await service.execute("Ubuntu", ["true"], admin=True, retries=0)
        self.assertFalse(service.tools_install_pending(UUID))
        service.note_tools_install(UUID, boot_uptime=1000, boot_id=boot)
        service._install_watch[UUID]["started"] = time.monotonic() - 50
        service.observe_boot(UUID, uptime=1040, boot_id=boot)
        self.assertTrue(service.install_settled(UUID))


class RestartBootTests(unittest.IsolatedAsyncioTestCase):
    async def test_a_restart_during_early_boot_does_not_call_prlctl(self) -> None:
        calls: list[tuple[str, ...]] = []

        class Vms:
            async def resolve(self, vm: str) -> str:
                return UUID

            async def status(self, vm: str) -> Any:
                return SimpleNamespace(status="running", name="Ubuntu", os="ubuntu")

            async def os_family(self, vm: str) -> str:
                return "linux"

        class Guest:
            async def execute(self, vm: str, command: list[str], **_kwargs: object) -> GuestExecResult:
                return GuestExecResult(
                    vm=vm, uuid=UUID, command=command, returncode=0, ok=True, stdout="3\n", stderr=""
                )

        async def runner(*args: str, timeout: float) -> CommandResult:
            calls.append(args)
            return CommandResult(args=args, returncode=0, stdout="", stderr="")

        lifecycle = VmLifecycle(Vms(), Guest(), runner)  # type: ignore[arg-type]
        with self.assertRaisesRegex(RuntimeError, "still booting"):
            await lifecycle.restart(UUID)
        self.assertEqual(calls, [])
        self.assertNotIn("prlctl", str(calls))


    async def test_a_restart_that_outlasts_prlctl_reports_the_state(self) -> None:
        from parallels_mcp.prl import PrlTimeoutError

        class Vms:
            async def resolve(self, vm: str) -> str:
                return UUID

            async def status(self, vm: str) -> Any:
                return SimpleNamespace(status="running", name="Ubuntu", os="ubuntu")

            async def os_family(self, vm: str) -> str:
                return "linux"

        class Guest:
            async def execute(self, vm: str, command: list[str], **_kwargs: object) -> GuestExecResult:
                return GuestExecResult(
                    vm=vm, uuid=UUID, command=command, returncode=0, ok=True, stdout="900\n", stderr=""
                )

        async def runner(*args: str, timeout: float) -> CommandResult:
            if args[0] == "restart":
                raise PrlTimeoutError("Parallels command timed out after 50.0s: prlctl restart")
            return CommandResult(args=args, returncode=0, stdout="", stderr="")

        lifecycle = VmLifecycle(Vms(), Guest(), runner)  # type: ignore[arg-type]
        lifecycle.state = AsyncMock(return_value="running")  # type: ignore[method-assign]
        result = await lifecycle.restart(UUID)
        self.assertTrue(result.ok)
        self.assertIn("vm_wait_ready", result.message)
        self.assertIn("running", result.message)

    async def test_a_restart_timeout_on_a_stopped_vm_still_raises(self) -> None:
        from parallels_mcp.prl import PrlTimeoutError

        class Vms:
            async def resolve(self, vm: str) -> str:
                return UUID

        async def runner(*args: str, timeout: float) -> CommandResult:
            raise PrlTimeoutError("timed out")

        lifecycle = VmLifecycle(Vms(), SimpleNamespace(), runner)  # type: ignore[arg-type]
        lifecycle._restart_too_early = AsyncMock(return_value=None)  # type: ignore[method-assign]
        lifecycle._require_running = AsyncMock(return_value=None)  # type: ignore[method-assign]
        lifecycle.state = AsyncMock(return_value="stopped")  # type: ignore[method-assign]
        with self.assertRaises(PrlTimeoutError):
            await lifecycle.restart(UUID)

class FifthRetestTests(JobTestCase):
    def test_the_start_script_resets_sigpipe_when_env_can(self) -> None:
        from parallels_mcp.jobs import _START_POSIX

        self.assertIn("env --default-signal=PIPE", _START_POSIX)
        self.assertIn("else", _START_POSIX.split("env --default-signal=PIPE true", 1)[1])

    async def test_background_start_omits_the_poll_argument(self) -> None:
        info = await self.service.start(JOB_UUID, "echo hi")
        command = self.guest.executed[0][1]
        self.assertEqual(len(command), 6)
        self.assertNotIn("", command)
        self.assertEqual(info.pid, 4242)

    async def test_a_fast_result_over_8kb_keeps_the_folder_and_the_tail(self) -> None:
        self.guest.state = "exited 0"
        self.guest.output = b"A" * 9000
        done = await self.service.run_bounded(JOB_UUID, "printf A", timeout_s=5, handoff_after_s=1, poll_s=0.01)
        self.assertTrue(done["ok"])
        self.assertTrue(done["stdout_truncated"])
        self.assertEqual(len(done["stdout"]), 7000)
        self.assertEqual(done["stderr"], "")
        self.assertTrue(done["stdout"])
        self.assertTrue(list(self.home.rglob("job-*.json")))
        rms = [command for _vm, command, _kwargs in self.guest.executed if command and command[0] == "rm"]
        self.assertEqual(rms, [])
        scripts = [command[2] for _vm, command, _kwargs in self.guest.executed if len(command) > 2]
        self.assertIn(__import__("parallels_mcp.jobs", fromlist=["_COLLECT_POSIX"])._COLLECT_POSIX, scripts)
        self.assertNotIn(__import__("parallels_mcp.jobs", fromlist=["_STATUS_POSIX"])._STATUS_POSIX, scripts)

    async def test_a_cut_tail_from_a_later_read_is_marked_truncated(self) -> None:
        info = self.write_registry("job-bigout")
        self.guest.output = b"B" * 9000
        self.guest.state = "exited 0"
        text, cut, code, readable = await self.service._read_finished(info, 0)
        self.assertTrue(readable)
        self.assertTrue(cut)
        self.assertEqual(code, 0)
        self.assertLess(len(text), 9000)
        self.assertTrue(text)

    async def test_an_unconfirmed_finish_is_not_an_empty_success(self) -> None:
        self.guest.state = "unknown"
        done = await self.service.run_bounded(JOB_UUID, "echo hi", timeout_s=60, handoff_after_s=0.05, poll_s=0.01)
        self.assertFalse(done["ok"])
        self.assertTrue(done["background"])
        self.assertEqual(done["stdout"], "")

    async def test_a_start_that_times_out_returns_a_job_id_inside_the_budget(self) -> None:
        from parallels_mcp.jobs import JobStartTimeout
        from parallels_mcp.prl import PrlTimeoutError

        self.guest.start_error = PrlTimeoutError("timed out")
        with self.assertRaises(JobStartTimeout) as caught:
            await self.service.start(JOB_UUID, "make", budget_s=9)
        self.assertTrue(caught.exception.info.id)
        self.assertTrue(self.registry_file(caught.exception.info.id).is_file())
        _vm, command, kwargs = self.guest.executed[-1]
        self.assertLessEqual(float(kwargs["timeout"]) * (1 + int(kwargs["retries"])), 9.5)
        self.guest.installing = True
        with self.assertRaisesRegex(RuntimeError, "being installed"):
            await self.service.start(JOB_UUID, "make", budget_s=9)

    async def test_a_stopped_vm_list_is_not_partial(self) -> None:
        self.write_registry("job-stopped1")
        self.guest.batch_error = RuntimeError(
            "The VM is not running (it is stopped). Start or resume it first with vm_start."
        )
        page = await self.service.summarize(JOB_UUID, budget_s=5)
        self.assertFalse(page["partial"])
        self.assertEqual(page["jobs"][0].state, "unknown")
        self.assertIn("not running", page["jobs"][0].state_reason)


class ToolsMissingTests(unittest.IsolatedAsyncioTestCase):
    async def test_not_installed_names_vm_install_tools(self) -> None:
        from parallels_mcp.guest import TOOLS_MISSING_MESSAGE, GuestSessionError

        async def runner(*_args: str, timeout: float, stdin=None) -> CommandResult:
            raise AssertionError("exec should not run when Tools is not installed")

        service = _service(Discovery(tools="not_installed"), runner)
        with self.assertRaisesRegex(RuntimeError, "Parallels Tools is not installed; use vm_install_tools"):
            await service.execute("Ubuntu", ["true"], admin=True, retries=0)
        self.assertIn("vm_install_tools", TOOLS_MISSING_MESSAGE)

        async def session(*_args: str, timeout: float, stdin=None) -> CommandResult:
            return CommandResult(args=_args, returncode=1, stdout="", stderr="Unable to open new session")

        missing = _service(Discovery(tools=""), session)
        with self.assertRaisesRegex(RuntimeError, "Parallels Tools is not installed; use vm_install_tools"):
            await missing.execute("Ubuntu", ["true"], retries=0)
        installed = _service(Discovery(tools="installed"), session)
        with self.assertRaises(GuestSessionError):
            await installed.execute("Ubuntu", ["true"], retries=0)


class NoticeGeneratorTests(unittest.TestCase):
    def test_versions_come_from_the_staged_prefix(self) -> None:
        import sys
        from pathlib import Path

        root = Path(__file__).resolve().parents[1]
        sys.path.insert(0, str(root / "scripts"))
        import generate_third_party_notices as gen

        with tempfile.TemporaryDirectory() as tmp:
            prefix = Path(tmp)
            dist = prefix / "lib" / "python3.12" / "site-packages" / "pip-26.1.2.dist-info"
            dist.mkdir(parents=True)
            (dist / "METADATA").write_text("Name: pip\nVersion: 26.1.2\nLicense-Expression: MIT\n", encoding="utf-8")
            (dist / "LICENSE.txt").write_text("pip license\n", encoding="utf-8")
            py = prefix / "lib" / "python3.12"
            py.mkdir(parents=True, exist_ok=True)
            (py / "LICENSE.txt").write_text("PSF license text\n", encoding="utf-8")
            native = prefix / "lib" / "python3.12" / "site-packages" / "cryptography"
            native.mkdir(parents=True)
            (native / "_rust.abi3.so").write_bytes(b"\x00OpenSSL 4.0.1\x00")
            own = prefix / "lib" / "python3.12" / "site-packages" / "vmbridge-1.0.2.dist-info"
            own.mkdir()
            (own / "METADATA").write_text("Name: vmbridge\nVersion: 1.0.2\n", encoding="utf-8")
            template = "Sparkle stays.\n\nPython packages\n---------------\n\nold body\n"
            template_path = prefix / "template.txt"
            template_path.write_text(template, encoding="utf-8")
            text = gen.generate(prefix, template_path)
        self.assertIn("Sparkle stays.", text)
        self.assertIn("pip 26.1.2", text)
        self.assertIn("pip license", text)
        self.assertNotIn("vmbridge 1.0.2", text)
        self.assertNotIn("old body", text)
        self.assertIn("CPython 3.12", text)
        self.assertIn("PSF-2.0", text)
        self.assertIn("PSF license text", text)
        self.assertIn("OpenSSL 4.0.1", text)
        self.assertNotIn("pip is omitted", text)
        self.assertIn("bzip2 1.0.8", text)
        self.assertIn("OpenSSL 3.5.9 (CPython runtime)", text)
        self.assertIn("libffi 3.8.0", text)
        self.assertIn("SQLite 3.53.1", text)

        root = Path(__file__).resolve().parents[1]
        lock = (root / "uv.lock").read_text(encoding="utf-8")
        notices = (root / "THIRD_PARTY_NOTICES").read_text(encoding="utf-8")
        for name, version in gen.macos_runtime_packages(lock):
            heading = gen.notice_heading(name, version)
            self.assertIn(heading, notices, heading)
        self.assertIn("bzip2 1.0.8", notices)
        self.assertNotIn("GNU readline is linked", notices)

        with tempfile.TemporaryDirectory() as tmp:
            bare = Path(tmp)
            missing = bare / "lib" / "python3.12" / "site-packages" / "demo-1.0.0.dist-info"
            missing.mkdir(parents=True)
            (missing / "METADATA").write_text(
                "Name: demo\nVersion: 1.0.0\nLicense-Expression: MIT\n", encoding="utf-8"
            )
            py = bare / "lib" / "python3.12"
            py.mkdir(parents=True, exist_ok=True)
            (py / "LICENSE.txt").write_text("PSF license text\n", encoding="utf-8")
            template_path = bare / "template.txt"
            template_path.write_text(template, encoding="utf-8")
            with self.assertRaises(gen.NoticeError) as caught:
                gen.generate(bare, template_path)
            self.assertIn("no license file", str(caught.exception))
            (missing / "LICENSE").write_text("demo license\n", encoding="utf-8")
            (missing / "METADATA").write_text(
                "Name: demo\nVersion: 1.0.0\nLicense-Expression: GPL-3.0-only\n",
                encoding="utf-8",
            )
            with self.assertRaises(gen.NoticeError) as caught:
                gen.generate(bare, template_path)
            self.assertIn("copyleft", str(caught.exception))

    def test_copyleft_suffixes_and_or_expressions(self) -> None:
        import sys
        from pathlib import Path

        root = Path(__file__).resolve().parents[1]
        sys.path.insert(0, str(root / "scripts"))
        import generate_third_party_notices as gen

        flagged = (
            "GPLv3",
            "GPLv2+",
            "LGPLv2+",
            "LGPLv3",
            "MPL2.0",
            "GPL-3.0-only",
            "LGPL-2.1-only",
            "MPL-2.0",
            "EPL-2.0",
            "CDDL-1.0",
            "CDDL-1.1",
            "CPL-1.0",
            "OSL-3.0",
            "Eclipse Public License - v 2.0",
            "Common Development and Distribution License",
            "GPL-2.0-only OR LGPL-2.1-only",
            "EPL-2.0 OR CDDL-1.0",
            "MIT AND GPL-2.0-only",
            "CDDL-1.0 AND MIT",
            "(MIT OR Apache-2.0) AND GPL-2.0-only",
        )
        allowed = (
            "MIT",
            "Apache-2.0 OR BSD-3-Clause",
            "MIT OR GPL-2.0-only",
            "MIT OR EPL-2.0",
            "Apache-2.0 OR CDDL-1.0",
            "MIT OR OSL-3.0",
            "MIT OR (GPL-2.0-only AND LGPL-2.1-only)",
            "see license text",
        )
        for identifier in flagged:
            self.assertTrue(gen._is_copyleft(identifier), identifier)
        for identifier in allowed:
            self.assertFalse(gen._is_copyleft(identifier), identifier)

        with tempfile.TemporaryDirectory() as tmp:
            prefix = Path(tmp)
            dist = prefix / "lib" / "python3.12" / "site-packages" / "demo-1.0.0.dist-info"
            dist.mkdir(parents=True)
            (dist / "METADATA").write_text(
                "Name: demo\nVersion: 1.0.0\nLicense-Expression: GPLv3\n", encoding="utf-8"
            )
            (dist / "LICENSE").write_text("demo license\n", encoding="utf-8")
            py = prefix / "lib" / "python3.12"
            (py / "LICENSE.txt").write_text("PSF license text\n", encoding="utf-8")
            template = prefix / "template.txt"
            template.write_text("Sparkle stays.\n\nPython packages\n---------------\n\n", encoding="utf-8")
            with self.assertRaises(gen.NoticeError) as caught:
                gen.generate(prefix, template)
            self.assertIn("GPLv3", str(caught.exception))
            (dist / "METADATA").write_text(
                "Name: demo\nVersion: 1.0.0\nLicense-Expression: MIT OR GPL-2.0-only\n",
                encoding="utf-8",
            )
            text = gen.generate(prefix, template)
            self.assertIn("demo 1.0.0", text)
            self.assertIn("MIT OR GPL-2.0-only", text)

    def test_runtime_notices_follow_the_staged_prefix(self) -> None:
        import json
        import sys
        from pathlib import Path

        root = Path(__file__).resolve().parents[1]
        sys.path.insert(0, str(root / "scripts"))
        import generate_third_party_notices as gen

        def prefix_with(directory: Path, pip_version: str, downloads: dict | None, tag: str = "20261026") -> None:
            dist = directory / "lib" / "python3.12" / "site-packages" / f"pip-{pip_version}.dist-info"
            dist.mkdir(parents=True)
            (dist / "METADATA").write_text(
                f"Name: pip\nVersion: {pip_version}\nLicense-Expression: MIT\n", encoding="utf-8"
            )
            (dist / "LICENSE.txt").write_text("pip license\n", encoding="utf-8")
            py = directory / "lib" / "python3.12"
            py.mkdir(parents=True, exist_ok=True)
            (py / "LICENSE.txt").write_text("PSF license text\n", encoding="utf-8")
            (directory / "BUILD").write_text(tag + "\n", encoding="utf-8")
            if downloads is not None:
                (directory / "downloads.json").write_text(json.dumps(downloads), encoding="utf-8")

        template = "Sparkle stays.\n\nPython packages\n---------------\n\n"
        pins = {
            "bzip2": {"version": "1.0.8"},
            "expat": {"version": "2.9.0"},
            "libffi": {"version": "3.8.0"},
            "mpdecimal": {"version": "4.0.0"},
            "openssl-3.5": {"version": "3.5.9"},
            "sqlite": {"version": "3530100", "actual_version": "3.53.1.0"},
            "tcl": {"version": "9.0.4"},
            "tk": {"version": "9.0.4"},
            "uuid": {"version": "1.0.3"},
            "xz": {"version": "5.8.4"},
            "zstd": {"version": "1.5.7"},
        }
        def write_template(directory: Path) -> Path:
            path = directory / "template.txt"
            path.write_text(template, encoding="utf-8")
            return path

        with tempfile.TemporaryDirectory() as tmp:
            bare = Path(tmp)
            newer = dict(pins)
            newer["expat"] = {"version": "2.11.0"}
            prefix_with(bare, "26.3.0", newer, tag="20261110")
            text = gen.generate(bare, write_template(bare))
            self.assertIn("pip 26.3.0", text)
            self.assertIn("expat 2.11.0", text)
            self.assertIn("tag 20261110", text)
            self.assertIn("OpenSSL 3.5.9 (CPython runtime)", text)
            self.assertNotIn("expat 2.9.0", text)
            self.assertNotIn("tag 20261026 (", text)
            self.assertNotIn("pip 26.2.2", text)

        with tempfile.TemporaryDirectory() as tmp:
            bare = Path(tmp)
            prefix_with(bare, "26.3.0", None, tag="20261110")
            text = gen.generate(bare, write_template(bare))
            self.assertIn("pip 26.3.0", text)
            self.assertIn("tag 20261110", text)
            self.assertIn("expat (version not in the staged prefix)", text)
            self.assertNotIn("expat 2.9.0", text)
            self.assertNotIn("pip 26.2.2", text)

        with tempfile.TemporaryDirectory() as tmp:
            bare = Path(tmp)
            prefix_with(bare, "26.2.2", pins, tag="20261026")
            text = gen.generate(bare, write_template(bare))
            self.assertIn("pip 26.2.2", text)
            self.assertIn("expat 2.9.0", text)
            self.assertIn("tag 20261026", text)

        with tempfile.TemporaryDirectory() as tmp:
            bare = Path(tmp)
            newer = dict(pins)
            newer["expat"] = {"version": "2.11.0"}
            prefix_with(bare, "26.3.0", newer, tag="20261110")
            text = gen.generate(bare, write_template(bare))
            bad = text.replace("expat 2.11.0", "expat 2.9.0")
            problems = gen._prefix_metadata_problems(bare, bad)
            self.assertTrue(any("expat 2.11.0" in item for item in problems), problems)
            with self.assertRaises(gen.NoticeError):
                raise gen.NoticeError(problems)

        with tempfile.TemporaryDirectory() as tmp:
            bare = Path(tmp)
            prefix_with(bare, "26.3.0", pins, tag="20261110")
            site = bare / "lib" / "python3.12" / "site-packages" / "pip-26.3.0.dist-info"
            for child in site.iterdir():
                child.unlink()
            site.rmdir()
            with self.assertRaises(gen.NoticeError) as caught:
                gen.generate(bare, write_template(bare))
            self.assertIn("missing pip", str(caught.exception))

        with tempfile.TemporaryDirectory() as tmp:
            bare = Path(tmp)
            incomplete = dict(pins)
            del incomplete["expat"]
            prefix_with(bare, "26.3.0", incomplete, tag="20261110")
            with self.assertRaises(gen.NoticeError) as caught:
                gen.generate(bare, write_template(bare))
            self.assertIn("expat", str(caught.exception))

        with tempfile.TemporaryDirectory() as tmp:
            bare = Path(tmp)
            prefix_with(bare, "26.3.0", None, tag="20261110")
            (bare / "downloads.json").write_text("{", encoding="utf-8")
            with self.assertRaises(gen.NoticeError) as caught:
                gen.generate(bare, write_template(bare))
            self.assertIn("not JSON", str(caught.exception))

        with tempfile.TemporaryDirectory() as tmp:
            bare = Path(tmp)
            prefix_with(bare, "26.3.0", pins, tag="20261110")
            (bare / "BUILD").unlink()
            with self.assertRaises(gen.NoticeError) as caught:
                gen.generate(bare, write_template(bare))
            self.assertIn("BUILD", str(caught.exception))

        # The shipped template's preamble names the reference snapshot
        # versions in prose. A newer tag with no downloads.json (what
        # `uv python install` really stages) must still build.
        real_template = root / "THIRD_PARTY_NOTICES"
        with tempfile.TemporaryDirectory() as tmp:
            bare = Path(tmp)
            prefix_with(bare, "26.3.0", None, tag="20261110")
            text = gen.generate(bare, real_template)
            self.assertIn("tag 20261110", text)
            self.assertIn("expat (version not in the staged prefix)", text)
            self.assertFalse(gen._has_heading(text, "expat 2.9.0"), "stale section heading emitted")
            self.assertTrue(gen._has_heading(text, "expat (version not in the staged prefix)"))
            # A stale section heading in the written notice still fails.
            bad = text.replace(
                "expat (version not in the staged prefix)\n" + "-" * len("expat (version not in the staged prefix)"),
                "expat 2.9.0\n" + "-" * len("expat 2.9.0"),
            )
            self.assertNotEqual(bad, text)
            problems = gen._prefix_metadata_problems(bare, bad)
            self.assertTrue(any("expat 2.9.0" in item for item in problems), problems)

        with tempfile.TemporaryDirectory() as tmp:
            bare = Path(tmp)
            newer = dict(pins)
            newer["expat"] = {"version": "2.11.0"}
            prefix_with(bare, "26.3.0", newer, tag="20261110")
            text = gen.generate(bare, real_template)
            self.assertTrue(gen._has_heading(text, "expat 2.11.0"))
            self.assertFalse(gen._has_heading(text, "expat 2.9.0"))


class OcrWarmupTests(unittest.IsolatedAsyncioTestCase):
    async def test_a_long_timeout_retries_fast_and_a_short_one_does_not(self) -> None:
        from parallels_mcp.ocr import OcrTimeoutError, recognize_text

        calls: list[bool] = []

        async def run(_image: bytes, options: dict[str, Any], _timeout: float) -> dict[str, Any]:
            calls.append(bool(options["accurate"]))
            if options["accurate"]:
                raise OcrTimeoutError("slow")
            return {"w": 2, "h": 2, "lines": [{"t": "Hi", "c": 0.5, "r": [0, 0, 1, 1]}]}

        with mock.patch("parallels_mcp.ocr._check_inputs", return_value=(b"img", [])), mock.patch(
            "parallels_mcp.ocr._run_script", run
        ):
            found = await recognize_text(b"img", timeout=30)
            self.assertEqual(calls, [True, False])
            self.assertEqual(found[0].text, "Hi")
            calls.clear()
            with self.assertRaises(OcrTimeoutError):
                await recognize_text(b"img", timeout=0.01)
            self.assertEqual(calls, [True])

    async def test_a_long_timeout_does_not_kill_the_recognizer(self) -> None:
        import asyncio

        from parallels_mcp.ocr import OcrTimeoutError, _run_script

        killed: list[int] = []

        class Proc:
            def __init__(self) -> None:
                self.returncode = None

            def kill(self) -> None:
                killed.append(1)
                self.returncode = -9

            async def wait(self) -> int:
                self.returncode = 0
                return 0

            async def communicate(self) -> tuple[bytes, bytes]:
                raise asyncio.TimeoutError

        async def create(*_args: object, **_kwargs: object) -> Proc:
            return Proc()

        with mock.patch("parallels_mcp.ocr._osascript_path", return_value="/bin/true"), mock.patch(
            "asyncio.create_subprocess_exec", create
        ):
            with self.assertRaises(OcrTimeoutError):
                await _run_script(b"img", {"accurate": True}, 30)
            self.assertEqual(killed, [])
            with self.assertRaises(OcrTimeoutError):
                await _run_script(b"img", {"accurate": True}, 0.01)
            self.assertEqual(killed, [1])


class CopyCleanupTests(unittest.IsolatedAsyncioTestCase):
    async def test_a_failed_partial_delete_does_not_say_the_folder_is_gone(self) -> None:
        from parallels_mcp.prl import CommandResult
        from parallels_mcp.transfer import FileTransferService

        class FailRemove(FakeGuestRunner):
            async def __call__(self, *args: str, timeout: float, stdin: Any = None) -> CommandResult:
                self.calls.append(args)
                text = " ".join(args)
                if "Remove-Item" in text:
                    return CommandResult(args=("prlctl", *args), returncode=1, stdout="", stderr="busy")
                return CommandResult(args=("prlctl", *args), returncode=0, stdout="", stderr="")

        class Always:
            async def __call__(self, *args: str, timeout: float, stdin: Any = None) -> BinaryCommandResult:
                return BinaryCommandResult(
                    args=("prlctl", *args), returncode=2, stdout_bytes=b"", stderr_bytes=b"tar: Unexpected EOF in archive\n"
                )

        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "sample.txt"
            src.write_bytes(b"abc")
            runner = FailRemove()
            vms = VmService(FakeJsonRunner())
            service = FileTransferService(vms, GuestService(vms, runner), Always())
            with mock.patch("parallels_mcp.transfer.asyncio.sleep", new=mock.AsyncMock()):
                with self.assertRaises(RuntimeError) as caught:
                    await service.copy_to_guest("Windows 11", src, r"C:\Temp\sample.txt")
            message = str(caught.exception)
            self.assertIn("A partial folder may still be in the guest", message)
            self.assertIn(".vmbridge-partial-", message)
            self.assertNotIn("Nothing was left", message)
            removes = [call for call in runner.calls if "Remove-Item" in " ".join(call)]
            self.assertGreaterEqual(len(removes), 3)
