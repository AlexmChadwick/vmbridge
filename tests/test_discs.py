"""Guest optical disc eject and host disconnect behavior."""

from __future__ import annotations

import asyncio
import unittest
from types import SimpleNamespace
from unittest import mock

from parallels_mcp.discs import disconnect, eject_guest
from parallels_mcp.prl import CommandResult, PrlCommandError


class _Guest:
    def __init__(self, *, family: str = "linux", ok: bool = True) -> None:
        self.family = family
        self.ok = ok
        self.scripts: list[str] = []
        self.vms = self

    async def os_family(self, uuid: str) -> str:
        return self.family

    async def run_shell(self, uuid: str, script: str, **kwargs: object):
        self.scripts.append(script)
        return SimpleNamespace(ok=self.ok)

    async def status(self, uuid: str):
        return SimpleNamespace(status="running")


class EjectGuestTests(unittest.IsolatedAsyncioTestCase):
    async def test_linux_guest_gets_the_shell_eject_script(self) -> None:
        guest = _Guest(family="linux")
        self.assertTrue(await eject_guest(guest, "u"))  # type: ignore[arg-type]
        script = guest.scripts[-1]
        self.assertIn("/dev/sr", script)
        self.assertIn("eject", script)
        self.assertNotIn("drutil", script)
        self.assertNotIn("Win32_CDROMDrive", script)

    async def test_windows_and_macos_scripts_are_chosen_by_family(self) -> None:
        windows = _Guest(family="windows")
        await eject_guest(windows, "u")  # type: ignore[arg-type]
        self.assertIn("Win32_CDROMDrive", windows.scripts[-1])
        macos = _Guest(family="macos")
        await eject_guest(macos, "u")  # type: ignore[arg-type]
        self.assertIn("drutil eject", macos.scripts[-1])

    async def test_a_failed_guest_exec_returns_false_without_raising(self) -> None:
        guest = _Guest(ok=False)
        self.assertFalse(await eject_guest(guest, "u"))  # type: ignore[arg-type]

    async def test_exec_errors_are_swallowed_and_reported_as_false(self) -> None:
        guest = _Guest()
        guest.run_shell = mock.AsyncMock(side_effect=RuntimeError("guest down"))  # type: ignore[method-assign]
        self.assertFalse(await eject_guest(guest, "u"))  # type: ignore[arg-type]

    async def test_when_os_family_cannot_be_read_linux_is_assumed(self) -> None:
        guest = _Guest()
        guest.os_family = mock.AsyncMock(side_effect=RuntimeError("no guest"))  # type: ignore[method-assign]
        await eject_guest(guest, "u")  # type: ignore[arg-type]
        self.assertIn("/dev/sr", guest.scripts[-1])


class DisconnectTests(unittest.IsolatedAsyncioTestCase):
    async def test_disconnect_continues_when_status_lookup_fails(self) -> None:
        guest = _Guest()
        guest.status = mock.AsyncMock(side_effect=RuntimeError("no status"))  # type: ignore[method-assign]
        calls: list[tuple[str, ...]] = []

        async def runner(*args: str, timeout: float) -> CommandResult:
            calls.append(args)
            return CommandResult(args=("prlctl", *args), returncode=0, stdout="", stderr="")

        await disconnect(guest, "u", runner=runner)  # type: ignore[arg-type]
        self.assertEqual(calls[0], ("set", "u", "--device-disconnect", "cdrom0"))

    async def test_a_running_vm_ejects_before_disconnecting_the_device(self) -> None:
        guest = _Guest()
        calls: list[tuple[str, ...]] = []

        async def runner(*args: str, timeout: float) -> CommandResult:
            calls.append(args)
            return CommandResult(args=("prlctl", *args), returncode=0, stdout="", stderr="")

        with mock.patch("parallels_mcp.discs.eject_guest", mock.AsyncMock(return_value=True)) as eject:
            await disconnect(guest, "u", runner=runner)  # type: ignore[arg-type]
        eject.assert_awaited_once()
        self.assertEqual(calls[0], ("set", "u", "--device-disconnect", "cdrom0"))

    async def test_remove_raises_when_both_disconnect_and_delete_fail(self) -> None:
        guest = _Guest()
        guest.status = mock.AsyncMock(return_value=SimpleNamespace(status="stopped"))  # type: ignore[method-assign]

        async def runner(*args: str, timeout: float) -> CommandResult:
            return CommandResult(args=("prlctl", *args), returncode=1, stdout="", stderr="nope")

        with self.assertRaises(PrlCommandError):
            await disconnect(guest, "u", runner=runner, remove=True)  # type: ignore[arg-type]

    async def test_remove_does_not_raise_when_disconnect_already_failed_but_delete_succeeds(self) -> None:
        guest = _Guest()
        guest.status = mock.AsyncMock(return_value=SimpleNamespace(status="stopped"))  # type: ignore[method-assign]
        seen: list[tuple[str, ...]] = []

        async def runner(*args: str, timeout: float) -> CommandResult:
            seen.append(args)
            rc = 1 if args[0] == "set" and "--device-disconnect" in args else 0
            return CommandResult(args=("prlctl", *args), returncode=rc, stdout="", stderr="")

        await disconnect(guest, "u", runner=runner, remove=True)  # type: ignore[arg-type]
        self.assertEqual(seen[-1][-1], "cdrom0")
        self.assertIn("--device-del", seen[-1])
