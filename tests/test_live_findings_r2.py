"""Second live round: install hints, stopped-VM errors, faster stop, restart wait."""

import asyncio
import os
import subprocess
import sys
import tempfile
import textwrap
import unittest
from types import SimpleNamespace
from typing import Any
from unittest import mock
from unittest.mock import AsyncMock

from parallels_mcp import guest_packages
from parallels_mcp.clipboard import CLIPBOARD_INSTALL, LINUX_GET
from parallels_mcp.desktop import WMCTRL_INSTALL, _windows_error
from parallels_mcp.guest import GuestExecResult, GuestSession
from parallels_mcp.lifecycle import VmLifecycle
from parallels_mcp.prl import CommandResult
from parallels_mcp.secret_ops import run_sudo

UUID = "22222222-2222-2222-2222-222222222222"


def _result(stderr: str = "", ok: bool = False) -> GuestExecResult:
    return GuestExecResult(vm=UUID, uuid=UUID, command=["sh"], returncode=0 if ok else 3, ok=ok, stdout="", stderr=stderr)


class InstallOfferTests(unittest.IsolatedAsyncioTestCase):
    async def test_a_stored_password_offers_the_vm_run_sudo_install(self) -> None:
        with mock.patch.object(guest_packages.secrets, "has_password", AsyncMock(return_value=True)):
            text = await guest_packages.install_offer(UUID, "wmctrl")
        self.assertIn('vm_run sudo=true command="apt-get install -y wmctrl"', text)
        self.assertIn("does not install it on its own", text)
        self.assertNotIn("\u2014", text)

    async def test_without_a_password_it_says_how_to_store_one(self) -> None:
        with mock.patch.object(guest_packages.secrets, "has_password", AsyncMock(return_value=False)):
            text = await guest_packages.install_offer(UUID, "wl-clipboard", CLIPBOARD_INSTALL)
        self.assertTrue(text.startswith(CLIPBOARD_INSTALL))
        self.assertIn("vm_set_signin_password", text)

    async def test_a_broken_secret_store_still_gives_the_hint(self) -> None:
        with mock.patch.object(guest_packages.secrets, "has_password", AsyncMock(side_effect=OSError("bad"))):
            text = await guest_packages.install_offer(UUID, "wmctrl")
        self.assertTrue(text.startswith("install wmctrl in the guest"))

    async def test_vm_windows_missing_wmctrl_names_the_package_and_the_offer(self) -> None:
        with mock.patch.object(guest_packages.secrets, "has_password", AsyncMock(return_value=True)):
            text = await _windows_error(UUID, _result(WMCTRL_INSTALL), "Could not list windows.")
        self.assertTrue(text.startswith(WMCTRL_INSTALL))
        self.assertIn("apt-get install -y wmctrl", text)


class ClipboardReadFallbackTests(unittest.TestCase):
    def _run(self, path: str, extra: dict[str, str]) -> subprocess.CompletedProcess:
        env = {"PATH": path, "HOME": tempfile.gettempdir(), "WAYLAND_DISPLAY": "wayland-0", **extra}
        return subprocess.run([sys.executable, "-c", LINUX_GET], capture_output=True, text=True, env=env, timeout=30)

    def test_with_no_tool_it_reads_through_gtk_when_gtk_is_there(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            os.makedirs(os.path.join(root, "gi"))
            with open(os.path.join(root, "gi", "__init__.py"), "w") as f:
                f.write("def require_version(*a):\n    pass\n")
            with open(os.path.join(root, "gi", "repository.py"), "w") as f:
                f.write(textwrap.dedent('''
                    class Gdk:
                        SELECTION_CLIPBOARD = 1
                    class _Clip:
                        def wait_for_text(self):
                            return "from gtk"
                    class Gtk:
                        @staticmethod
                        def init_check(argv):
                            return (True, argv)
                        class Clipboard:
                            @staticmethod
                            def get(selection):
                                return _Clip()
                '''))
            empty = os.path.join(root, "bin")
            os.makedirs(empty)
            done = self._run(empty, {"PYTHONPATH": root})
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(done.stdout, "from gtk")

    def test_with_no_tool_and_no_gtk_it_names_the_package(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            os.makedirs(os.path.join(root, "gi"))
            with open(os.path.join(root, "gi", "__init__.py"), "w") as f:
                f.write("raise ImportError('no gi here')\n")
            done = self._run(root, {"PYTHONPATH": root})
        self.assertEqual(done.returncode, 3)
        self.assertIn(CLIPBOARD_INSTALL, done.stderr)


class _Vms:
    def __init__(self, states: list[str], name: str = "vmb-test-x") -> None:
        self.states = list(states)
        self.name = name

    async def resolve(self, vm: str) -> str:
        return UUID

    async def status(self, vm: str) -> Any:
        state = self.states[0] if len(self.states) == 1 else self.states.pop(0)
        return SimpleNamespace(status=state, os="ubuntu", name=self.name)

    async def os_family(self, vm: str) -> str:
        return "linux"


class _Guest:
    def __init__(self, signed_in: bool = False, ok: bool = True, uptime: str = "120") -> None:
        self.signed_in = signed_in
        self.ok = ok
        self.uptime = uptime
        self.commands: list[list[str]] = []

    async def session(self, vm: str, *, fresh: bool = False) -> GuestSession:
        return GuestSession(user="dev", uid=1000, home="/home/dev", signed_in=self.signed_in)

    async def execute(self, vm: str, command: list[str], **kwargs: Any) -> GuestExecResult:
        self.commands.append(command)
        return GuestExecResult(vm=vm, uuid=UUID, command=command, returncode=0 if self.ok else 1, ok=self.ok, stdout=self.uptime, stderr="")


def _no_prlctl(calls: list[tuple[str, ...]]):
    async def runner(*args: str, timeout: float) -> CommandResult:
        calls.append(args)
        return CommandResult(args=("prlctl", *args), returncode=0, stdout="done", stderr="")

    return runner


class StoppedVmTests(unittest.IsolatedAsyncioTestCase):
    async def test_suspend_pause_and_restart_on_a_stopped_vm_say_use_vm_start(self) -> None:
        for action in ("suspend", "pause", "restart"):
            calls: list[tuple[str, ...]] = []
            lifecycle = VmLifecycle(_Vms(["stopped"]), _Guest(), _no_prlctl(calls))  # type: ignore[arg-type]
            with self.assertRaises(RuntimeError) as caught:
                await getattr(lifecycle, action)(UUID)
            self.assertIn("vmb-test-x is stopped", str(caught.exception))
            self.assertIn("vm_start", str(caught.exception))
            self.assertEqual(calls, [], action)

    async def test_restart_on_a_paused_vm_says_use_vm_resume(self) -> None:
        lifecycle = VmLifecycle(_Vms(["paused"]), _Guest(), _no_prlctl([]))  # type: ignore[arg-type]
        with self.assertRaisesRegex(RuntimeError, "vm_resume"):
            await lifecycle.restart(UUID)

    async def test_suspend_on_a_running_vm_still_runs(self) -> None:
        calls: list[tuple[str, ...]] = []
        lifecycle = VmLifecycle(_Vms(["running"]), _Guest(), _no_prlctl(calls))  # type: ignore[arg-type]
        await lifecycle.suspend(UUID)
        self.assertEqual(calls[0][0], "suspend")

    async def test_sudo_on_a_stopped_vm_says_so_before_loading_the_password(self) -> None:
        class Guest:
            vms = _Vms(["stopped"])

            async def _require_commandable(self, uuid: str) -> None:
                raise RuntimeError("The VM is not running (it is stopped). Start or resume it first with vm_start.")

        with mock.patch("parallels_mcp.secret_ops.secrets.get_password", AsyncMock()) as get_password:
            with self.assertRaisesRegex(RuntimeError, "vm_start"):
                await run_sudo(Guest(), UUID, "id")
        get_password.assert_not_called()


class FasterStopTests(unittest.IsolatedAsyncioTestCase):
    async def test_nobody_signed_in_shuts_down_from_inside_without_acpi(self) -> None:
        calls: list[tuple[str, ...]] = []
        guest = _Guest(signed_in=False)
        lifecycle = VmLifecycle(_Vms(["running", "running", "stopped"]), guest, _no_prlctl(calls))  # type: ignore[arg-type]
        result = await lifecycle.stop(UUID, check_interval=0)
        self.assertTrue(result.ok)
        self.assertIn("shut down from inside", result.message)
        self.assertEqual(calls, [])
        self.assertIn("systemctl poweroff", " ".join(guest.commands[0]))

    async def test_someone_signed_in_keeps_the_acpi_button(self) -> None:
        calls: list[tuple[str, ...]] = []
        guest = _Guest(signed_in=True)
        lifecycle = VmLifecycle(_Vms(["running"]), guest, _no_prlctl(calls))  # type: ignore[arg-type]
        await lifecycle.stop(UUID)
        self.assertEqual(calls, [("stop", UUID, "--acpi")])
        self.assertEqual(guest.commands, [])

    async def test_a_failed_inside_shutdown_falls_back_to_acpi(self) -> None:
        calls: list[tuple[str, ...]] = []
        lifecycle = VmLifecycle(_Vms(["running"]), _Guest(signed_in=False, ok=False), _no_prlctl(calls))  # type: ignore[arg-type]
        result = await lifecycle.stop(UUID)
        self.assertEqual(calls, [("stop", UUID, "--acpi")])
        self.assertTrue(result.message.startswith("Nobody is signed in"))

    async def test_a_slow_shutdown_says_when_to_retry_and_later_calls_say_it_is_stopping(self) -> None:
        lifecycle = VmLifecycle(_Vms(["running"]), _Guest(signed_in=False), _no_prlctl([]))  # type: ignore[arg-type]
        with mock.patch("parallels_mcp.lifecycle.GRACEFUL_STOP_S", 0.05):
            result = await lifecycle.stop(UUID, check_interval=0.01)
        self.assertFalse(result.ok)
        self.assertIn("Retry in about 15s", result.message)
        self.assertIn("force=true", result.message)
        note = await lifecycle.stopping_note(UUID)
        self.assertIsNotNone(note)
        self.assertIn("still shutting down", note or "")
        with self.assertRaisesRegex(RuntimeError, "still shutting down"):
            await lifecycle.suspend(UUID)

    async def test_the_stopping_note_clears_once_the_vm_is_stopped(self) -> None:
        vms = _Vms(["running"])
        lifecycle = VmLifecycle(vms, _Guest(signed_in=False), _no_prlctl([]))  # type: ignore[arg-type]
        with mock.patch("parallels_mcp.lifecycle.GRACEFUL_STOP_S", 0.05):
            await lifecycle.stop(UUID, check_interval=0.01)
        vms.states = ["stopped"]
        self.assertIsNone(await lifecycle.stopping_note(UUID))


class StopRaceTests(unittest.IsolatedAsyncioTestCase):
    async def test_a_suspend_sent_while_a_graceful_stop_waits_is_refused(self) -> None:
        release = asyncio.Event()
        calls: list[tuple[str, ...]] = []

        async def runner(*args: str, timeout: float) -> CommandResult:
            calls.append(args)
            if args[0] == "stop":
                await release.wait()
            return CommandResult(args=("prlctl", *args), returncode=0, stdout="done", stderr="")

        lifecycle = VmLifecycle(_Vms(["running"]), _Guest(signed_in=True), runner)  # type: ignore[arg-type]
        stopping = asyncio.create_task(lifecycle.stop(UUID))
        await asyncio.sleep(0.01)
        with self.assertRaisesRegex(RuntimeError, "still shutting down"):
            await lifecycle.suspend(UUID)
        release.set()
        result = await stopping
        self.assertTrue(result.ok)
        self.assertNotIn(("suspend", UUID), calls)
        self.assertIsNone(lifecycle._stopping_since(UUID))


class RestartWaitTests(unittest.IsolatedAsyncioTestCase):
    async def test_an_early_restart_says_how_many_seconds_to_wait(self) -> None:
        lifecycle = VmLifecycle(_Vms(["running"]), _Guest(uptime="7\n"), _no_prlctl([]))  # type: ignore[arg-type]
        reason = await lifecycle._restart_too_early(UUID)
        self.assertIn("started 7s ago", reason or "")
        self.assertIn("Wait about 15s", reason or "")

    async def test_a_guest_that_does_not_answer_says_wait_after_wait_ready(self) -> None:
        lifecycle = VmLifecycle(_Vms(["running"]), _Guest(ok=False), _no_prlctl([]))  # type: ignore[arg-type]
        reason = await lifecycle._restart_too_early(UUID)
        self.assertIn("vm_wait_ready", reason or "")
        self.assertIn("20s", reason or "")

    async def test_a_guest_up_long_enough_is_allowed(self) -> None:
        lifecycle = VmLifecycle(_Vms(["running"]), _Guest(uptime="300\n"), _no_prlctl([]))  # type: ignore[arg-type]
        self.assertIsNone(await lifecycle._restart_too_early(UUID))


if __name__ == "__main__":
    unittest.main()
