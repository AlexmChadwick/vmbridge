"""Post-exec Tools hints must lose to isolation.

The pre-exec gate already refuses an unreadable or isolated config. These tests
let that first config.pvs read succeed (isolation off) and only then make the
config unreadable or isolated, so a revert of the post-exec check is visible.
"""

from __future__ import annotations

import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from parallels_mcp.guest import (
    ISOLATED_MESSAGE,
    ISOLATION_UNVERIFIED_MESSAGE,
    TOOLS_INSTALLING_MESSAGE,
    TOOLS_MISSING_MESSAGE,
    GuestService,
)
from parallels_mcp.prl import BinaryCommandResult, CommandResult
from parallels_mcp.vm import VmService
from tests.isolation_home import make_vm_home

UUID = "11111111-1111-1111-1111-111111111111"
REFUSED = "Unable to open new session\n"
_ISOLATED_PVS = (
    "<ParallelsVirtualMachine><Settings><IsolatedVm>1</IsolatedVm></Settings></ParallelsVirtualMachine>"
)


class Discovery:
    def __init__(self, home: str, tools: str) -> None:
        self.home = home
        self.tools = tools

    async def __call__(self, *args: str, timeout: float) -> list[dict[str, Any]]:
        row = {
            "uuid": UUID,
            "name": "Ubuntu",
            "status": "running",
            "OS": "ubuntu",
            "GuestTools": {"state": self.tools},
            "Home": self.home,
        }
        if args[:3] in {("list", "-a", "-j"), ("list", "-i", "-j")}:
            return [row]
        raise AssertionError(args)


class ConfigAfterPreexec:
    """First config.pvs read is the real file. Later reads follow ``mode``."""

    def __init__(self, mode: str) -> None:
        self.mode = mode
        self.reads = 0
        self._real = Path.read_text
        self._patch: Any = None

    def __enter__(self) -> "ConfigAfterPreexec":
        def read(path: Path, *args: Any, **kwargs: Any) -> str:
            if path.name != "config.pvs":
                return self._real(path, *args, **kwargs)
            self.reads += 1
            if self.reads <= 1:
                return self._real(path, *args, **kwargs)
            if self.mode == "unverified":
                raise OSError("Permission denied")
            if self.mode == "isolated":
                return _ISOLATED_PVS
            raise AssertionError(self.mode)

        self._patch = mock.patch.object(Path, "read_text", read)
        self._patch.start()
        return self

    def __exit__(self, *exc: object) -> bool:
        self._patch.stop()
        return False


def _runner() -> Any:
    async def runner(*args: str, timeout: float, stdin: str | None = None) -> CommandResult:
        return CommandResult(args=args, returncode=1, stdout="", stderr=REFUSED)

    return runner


def _service(home: str, tools: str, *, installing: bool) -> GuestService:
    service = GuestService(VmService(Discovery(home, tools)), _runner())
    if installing:
        service.note_tools_install(UUID)
    return service


class PostExecIsolationTests(unittest.IsolatedAsyncioTestCase):
    def _expect(self, mode: str) -> str:
        return ISOLATION_UNVERIFIED_MESSAGE if mode == "unverified" else ISOLATED_MESSAGE

    async def _session(self, mode: str, tools: str, *, installing: bool, tools_message: str) -> None:
        home = make_vm_home(isolated=0)
        service = _service(home, tools, installing=installing)
        with ConfigAfterPreexec(mode) as seen:
            with self.assertRaises(RuntimeError) as caught:
                await service.session("Ubuntu", fresh=True, attempts=1)
        self.assertGreater(seen.reads, 1)
        self.assertEqual(str(caught.exception), self._expect(mode))
        self.assertNotIn(tools_message, str(caught.exception))

    async def _execute(self, mode: str) -> None:
        home = make_vm_home(isolated=0)
        service = _service(home, "installed", installing=True)
        with ConfigAfterPreexec(mode) as seen:
            with self.assertRaises(RuntimeError) as caught:
                await service.execute("Ubuntu", ["true"], admin=True, retries=0)
        self.assertGreater(seen.reads, 1)
        self.assertEqual(str(caught.exception), self._expect(mode))
        self.assertNotIn(TOOLS_INSTALLING_MESSAGE, str(caught.exception))

    async def _execute_binary(self, mode: str) -> None:
        home = make_vm_home(isolated=0)
        service = _service(home, "installed", installing=True)

        async def binary(
            *args: str,
            timeout: float | None = None,
            stdin: bytes | None = None,
            stdin_path: Any = None,
            on_stdin: Any = None,
        ) -> BinaryCommandResult:
            return BinaryCommandResult(args=tuple(args), returncode=1, stdout_bytes=b"", stderr_bytes=REFUSED.encode())

        with ConfigAfterPreexec(mode) as seen, mock.patch("parallels_mcp.prl.run_prlctl_binary", binary):
            with self.assertRaises(RuntimeError) as caught:
                await service.execute_binary("Ubuntu", ["tar", "cf", "-"], admin=True, retries=0)
        self.assertGreater(seen.reads, 1)
        self.assertEqual(str(caught.exception), self._expect(mode))
        self.assertNotIn(TOOLS_INSTALLING_MESSAGE, str(caught.exception))


class SessionPostExecIsolationTests(PostExecIsolationTests):
    async def test_unverified_isolation_outranks_tools_not_installed(self) -> None:
        await self._session("unverified", "not_installed", installing=False, tools_message=TOOLS_MISSING_MESSAGE)

    async def test_isolated_outranks_tools_not_installed(self) -> None:
        await self._session("isolated", "not_installed", installing=False, tools_message=TOOLS_MISSING_MESSAGE)

    async def test_unverified_isolation_outranks_tools_installing(self) -> None:
        await self._session("unverified", "installed", installing=True, tools_message=TOOLS_INSTALLING_MESSAGE)

    async def test_isolated_outranks_tools_installing(self) -> None:
        await self._session("isolated", "installed", installing=True, tools_message=TOOLS_INSTALLING_MESSAGE)


class ExecPostExecIsolationTests(PostExecIsolationTests):
    async def test_unverified_isolation_outranks_tools_installing(self) -> None:
        await self._execute("unverified")

    async def test_isolated_outranks_tools_installing(self) -> None:
        await self._execute("isolated")


class ExecuteBinaryPostExecIsolationTests(PostExecIsolationTests):
    async def test_unverified_isolation_outranks_tools_installing(self) -> None:
        await self._execute_binary("unverified")

    async def test_isolated_outranks_tools_installing(self) -> None:
        await self._execute_binary("isolated")
