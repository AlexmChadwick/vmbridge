"""ClipboardService behavior across guest OS families."""

from __future__ import annotations

import asyncio
import unittest
from unittest import mock

from parallels_mcp.clipboard import CLIPBOARD_INSTALL, ClipboardError, ClipboardService, explain_clipboard_failure
from parallels_mcp.guest import GuestExecResult


class _Guest:
    def __init__(self, family: str = "linux") -> None:
        self.family = family
        self.vms = self
        self.calls: list[tuple[str, list]] = []

    async def os_family(self, _uuid: str) -> str:
        return self.family

    async def execute(self, vm: str, command: list[str], **kwargs: object) -> GuestExecResult:
        self.calls.append(("execute", command))
        return GuestExecResult(
            vm=vm,
            uuid=vm,
            command=command,
            returncode=0,
            ok=True,
            stdout="hello",
            stderr="",
            ran_as="user",
        )

    async def run_shell(self, vm: str, script: str, **kwargs: object) -> GuestExecResult:
        self.calls.append(("run_shell", [script]))
        return GuestExecResult(
            vm=vm,
            uuid=vm,
            command=["powershell"],
            returncode=0,
            ok=True,
            stdout="from-ps",
            stderr="",
            ran_as="SYSTEM",
        )


class ClipboardServiceTests(unittest.TestCase):
    def test_windows_reads_through_powershell(self) -> None:
        guest = _Guest("windows")
        text = asyncio.run(ClipboardService(guest).get("v"))  # type: ignore[arg-type]
        self.assertEqual(text, "from-ps")
        self.assertEqual(guest.calls[0][0], "run_shell")

    def test_windows_get_as_system_with_empty_output_explains_the_limit(self) -> None:
        guest = _Guest("windows")
        guest.run_shell = mock.AsyncMock(  # type: ignore[method-assign]
            return_value=GuestExecResult(
                vm="v",
                uuid="v",
                command=["powershell"],
                returncode=0,
                ok=True,
                stdout="",
                stderr="",
                ran_as="SYSTEM",
            )
        )
        with self.assertRaises(ClipboardError) as caught:
            asyncio.run(ClipboardService(guest).get("v"))  # type: ignore[arg-type]
        self.assertIn("SYSTEM", str(caught.exception))
        self.assertIn("vm_read_screen", str(caught.exception))

    def test_macos_uses_pbcopy_for_set(self) -> None:
        guest = _Guest("macos")

        async def execute(vm: str, command: list[str], **kwargs: object) -> GuestExecResult:
            self.assertEqual(command[0], "pbcopy")
            return GuestExecResult(vm=vm, uuid=vm, command=command, returncode=0, ok=True, stdout="", stderr="")

        guest.execute = execute  # type: ignore[method-assign]
        method = asyncio.run(ClipboardService(guest).set("v", "text"))  # type: ignore[arg-type]
        self.assertEqual(method, "pbcopy")

    def test_linux_install_hint_includes_vm_run_offer(self) -> None:
        guest = _Guest("linux")
        guest.execute = mock.AsyncMock(  # type: ignore[method-assign]
            return_value=GuestExecResult(
                vm="v",
                uuid="v",
                command=["python3"],
                returncode=3,
                ok=False,
                stdout="",
                stderr=CLIPBOARD_INSTALL + "\n",
            )
        )
        with mock.patch(
            "parallels_mcp.guest_packages.install_offer",
            mock.AsyncMock(return_value=CLIPBOARD_INSTALL + ' vm_run sudo=true command="apt-get install -y wl-clipboard"'),
        ):
            with self.assertRaises(ClipboardError) as caught:
                asyncio.run(ClipboardService(guest).get("v"))  # type: ignore[arg-type]
        self.assertIn("vm_run", str(caught.exception))


class ExplainClipboardFailureTests(unittest.TestCase):
    def test_no_session_is_actionable(self) -> None:
        message = explain_clipboard_failure("cannot open display", note="nobody is signed in")
        self.assertIn("vm_sign_in", message)

    def test_install_hint_passes_through(self) -> None:
        message = explain_clipboard_failure("no clipboard tool on guest")
        self.assertEqual(message, CLIPBOARD_INSTALL)

    def test_stderr_and_note_are_combined(self) -> None:
        message = explain_clipboard_failure("broken", note="guest said no")
        self.assertIn("broken", message)
        self.assertIn("guest said no", message)
