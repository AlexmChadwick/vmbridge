"""Guest clipboard failures name the missing tool or the missing desktop session."""

from __future__ import annotations

import asyncio
import subprocess
import sys
import unittest

from parallels_mcp.desktop import NO_DESKTOP_HINT
from parallels_mcp.clipboard import (
    CLIPBOARD_INSTALL,
    LINUX_GET,
    NO_DESKTOP_SESSION,
    ClipboardError,
    ClipboardService,
    explain_clipboard_failure,
)
from parallels_mcp.guest import GuestExecResult

from tests.guest_env import empty_tool_path


class ScriptTests(unittest.TestCase):
    def test_get_without_a_display_names_the_session(self) -> None:
        stub = empty_tool_path()
        self.addCleanup(stub.cleanup)
        env = stub.environ()
        result = subprocess.run(
            [sys.executable, "-c", LINUX_GET], capture_output=True, text=True, timeout=10, env=env
        )
        self.assertEqual(result.returncode, 3)
        self.assertIn(NO_DESKTOP_SESSION, result.stderr)

    def test_get_without_a_clipboard_tool_names_the_package(self) -> None:
        stub = empty_tool_path()
        self.addCleanup(stub.cleanup)
        # Empty PATH so host xclip/wl-paste under /usr/bin or next to sys.executable are not found.
        env = stub.environ(DISPLAY=":0")
        result = subprocess.run(
            [sys.executable, "-c", LINUX_GET], capture_output=True, text=True, timeout=10, env=env
        )
        self.assertEqual(result.returncode, 3)
        self.assertIn(CLIPBOARD_INSTALL, result.stderr)

    def test_a_display_error_or_the_guest_note_becomes_the_session_sentence(self) -> None:
        self.assertEqual(
            explain_clipboard_failure("Error: Can't open display: :0"),
            NO_DESKTOP_HINT,
        )
        self.assertEqual(
            explain_clipboard_failure("", "nobody is signed in to the guest desktop; ran as dev without a desktop session"),
            NO_DESKTOP_HINT,
        )
        self.assertEqual(explain_clipboard_failure("no clipboard tool: install wl-clipboard or xclip"), CLIPBOARD_INSTALL)


class _Guest:
    def __init__(self, family: str, result: GuestExecResult) -> None:
        self.family = family
        self.result = result
        self.vms = self

    async def os_family(self, _uuid: str) -> str:
        return self.family

    async def execute(self, vm: str, command: list[str], **_kwargs: object) -> GuestExecResult:
        return self.result.model_copy(update={"vm": vm, "uuid": vm, "command": command})


class ServiceTests(unittest.TestCase):
    def test_get_raises_the_actionable_sentence(self) -> None:
        guest = _Guest(
            "linux",
            GuestExecResult(
                vm="v",
                uuid="v",
                command=["python3"],
                returncode=3,
                ok=False,
                stdout="",
                stderr=CLIPBOARD_INSTALL + "\n",
            ),
        )
        with self.assertRaises(ClipboardError) as caught:
            asyncio.run(ClipboardService(guest).get("v"))  # type: ignore[arg-type]
        self.assertTrue(str(caught.exception).startswith(CLIPBOARD_INSTALL))
        self.assertIn('vm_run sudo=true command="apt-get install -y wl-clipboard"', str(caught.exception))
