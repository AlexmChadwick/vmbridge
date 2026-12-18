"""Job-start, vm_wait_ready, and vm_install_tools hints must lose to isolation.

These paths read config.pvs only for the hint, so an OSError on that read is unverified
for the whole call. Restoring the pre-fix file makes the Tools sentence come back.
"""

from __future__ import annotations

import atexit
import os
from pathlib import Path
import shutil
import tempfile
import unittest
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any
from unittest import mock

_HOME = tempfile.mkdtemp(prefix="pmcp-test-isolation-hints-")
os.environ["PARALLELS_MCP_HOME"] = _HOME
os.environ["PARALLELS_MCP_NO_ELICIT"] = "1"

from parallels_mcp import server  # noqa: E402
from parallels_mcp.files import GuestFileService  # noqa: E402
from parallels_mcp.gate import Target  # noqa: E402
from parallels_mcp.guest import (  # noqa: E402
    ISOLATED_MESSAGE,
    ISOLATION_UNVERIFIED_MESSAGE,
    TOOLS_INSTALLING_MESSAGE,
    GuestSessionError,
)
from parallels_mcp.jobs import JobService  # noqa: E402
from parallels_mcp.lifecycle import VmLifecycle  # noqa: E402
from parallels_mcp.policy import Scope  # noqa: E402
from parallels_mcp.prl import PrlTimeoutError  # noqa: E402
from tests.isolation_home import make_vm_home  # noqa: E402
from tests.test_jobs import UUID, FakeGuest  # noqa: E402

atexit.register(shutil.rmtree, _HOME, ignore_errors=True)


class UnreadableConfig:
    """Every config.pvs read raises OSError. Other reads are unchanged."""

    def __init__(self) -> None:
        self.reads = 0
        self._real = Path.read_text
        self._patch: Any = None

    def __enter__(self) -> "UnreadableConfig":
        def read(path: Path, *args: Any, **kwargs: Any) -> str:
            if path.name == "config.pvs":
                self.reads += 1
                raise OSError("Permission denied")
            return self._real(path, *args, **kwargs)

        self._patch = mock.patch.object(Path, "read_text", read)
        self._patch.start()
        return self

    def __exit__(self, *exc: object) -> bool:
        self._patch.stop()
        return False


class HomeVms:
    def __init__(self, home: str) -> None:
        self.home = home

    async def status(self, vm: str) -> SimpleNamespace:
        return SimpleNamespace(os="ubuntu", status="running", home_path=self.home, name="Ubuntu")


class RaisingGuest:
    def __init__(self, exc: BaseException) -> None:
        self.exc = exc

    async def execute(self, vm: str, command: list[str], **kwargs: Any) -> Any:
        raise self.exc


class JobStartIsolationTests(unittest.IsolatedAsyncioTestCase):
    def _guest(self, home: str) -> FakeGuest:
        guest = FakeGuest()

        async def status(_vm: str) -> SimpleNamespace:
            return SimpleNamespace(uuid=UUID, status="running", os="linux", home_path=home)

        guest.vms.status = status  # type: ignore[method-assign]
        guest.installing = True
        guest.start_error = PrlTimeoutError("timed out")
        return guest

    async def _start(self, guest: FakeGuest) -> str:
        service = JobService(guest, GuestFileService(guest))  # type: ignore[arg-type]
        with self.assertRaises(RuntimeError) as caught:
            await service.start(UUID, "make", budget_s=9)
        return str(caught.exception)

    async def test_unverified_isolation_outranks_tools_installing(self) -> None:
        guest = self._guest(make_vm_home(isolated=0))
        with UnreadableConfig() as seen:
            message = await self._start(guest)
        self.assertGreaterEqual(seen.reads, 1)
        self.assertEqual(message, ISOLATION_UNVERIFIED_MESSAGE)
        self.assertNotIn(TOOLS_INSTALLING_MESSAGE, message)

    async def test_isolated_outranks_tools_installing(self) -> None:
        message = await self._start(self._guest(make_vm_home(isolated=1)))
        self.assertEqual(message, ISOLATED_MESSAGE)
        self.assertNotIn(TOOLS_INSTALLING_MESSAGE, message)


class WaitReadyIsolationTests(unittest.IsolatedAsyncioTestCase):
    async def _wait(self, home: str, exc: BaseException) -> str:
        service = VmLifecycle(HomeVms(home), RaisingGuest(exc))  # type: ignore[arg-type]
        with self.assertRaises(PrlTimeoutError) as caught:
            await service.wait_ready(UUID, timeout=0.05, poll_interval=0.01)
        return str(caught.exception)

    async def test_unverified_isolation_outranks_tools_installing(self) -> None:
        home = make_vm_home(isolated=0)
        with UnreadableConfig() as seen:
            message = await self._wait(home, RuntimeError(TOOLS_INSTALLING_MESSAGE))
        self.assertGreaterEqual(seen.reads, 1)
        self.assertEqual(message, ISOLATION_UNVERIFIED_MESSAGE)
        self.assertNotIn("being installed", message)

    async def test_isolated_outranks_tools_installing(self) -> None:
        message = await self._wait(make_vm_home(isolated=1), RuntimeError(TOOLS_INSTALLING_MESSAGE))
        self.assertEqual(message, ISOLATED_MESSAGE)
        self.assertNotIn("being installed", message)

    async def test_unverified_isolation_outranks_tools_not_installed(self) -> None:
        home = make_vm_home(isolated=0)
        with UnreadableConfig() as seen:
            message = await self._wait(home, GuestSessionError("no"))
        self.assertGreaterEqual(seen.reads, 1)
        self.assertEqual(message, ISOLATION_UNVERIFIED_MESSAGE)
        self.assertNotIn("vm_install_tools", message)

    async def test_isolated_outranks_tools_not_installed(self) -> None:
        message = await self._wait(make_vm_home(isolated=1), GuestSessionError("no"))
        self.assertEqual(message, ISOLATED_MESSAGE)
        self.assertNotIn("vm_install_tools", message)


class InstallToolsIsolationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        scope = Scope(kind="mac", client="test")
        self.target = Target(uuid=UUID, name="Ubuntu", scope=scope, client="test")

    async def _install(self, home: str, *, tools_state: str, pending: bool) -> str:
        status = SimpleNamespace(
            guest_tools_state=tools_state,
            guest_tools_version=None,
            home_path=home,
            optical_discs={},
            architecture="arm64",
        )

        @asynccontextmanager
        async def quiet_audit(*_args: Any, **_kwargs: Any):
            yield None

        with (
            mock.patch.object(server.S.gate, "target", mock.AsyncMock(return_value=self.target)),
            mock.patch.object(server.S.gate, "audit", quiet_audit),
            mock.patch.object(server.S.vms, "status", mock.AsyncMock(return_value=status)),
            mock.patch.object(server.S.guest, "tools_install_pending", return_value=pending),
        ):
            with self.assertRaises(RuntimeError) as caught:
                await server.vm_install_tools(SimpleNamespace(), vm=UUID)
        return str(caught.exception)

    async def test_unverified_isolation_outranks_tools_installing(self) -> None:
        home = make_vm_home(isolated=0)
        with UnreadableConfig() as seen:
            message = await self._install(home, tools_state="installing", pending=False)
        self.assertGreaterEqual(seen.reads, 1)
        self.assertEqual(message, ISOLATION_UNVERIFIED_MESSAGE)
        self.assertNotIn(TOOLS_INSTALLING_MESSAGE, message)

    async def test_isolated_outranks_tools_installing(self) -> None:
        message = await self._install(make_vm_home(isolated=1), tools_state="installing", pending=False)
        self.assertEqual(message, ISOLATED_MESSAGE)
        self.assertNotIn(TOOLS_INSTALLING_MESSAGE, message)

    async def test_unverified_isolation_outranks_tools_not_installed(self) -> None:
        home = make_vm_home(isolated=0)
        with UnreadableConfig() as seen:
            message = await self._install(home, tools_state="not_installed", pending=True)
        self.assertGreaterEqual(seen.reads, 1)
        self.assertEqual(message, ISOLATION_UNVERIFIED_MESSAGE)
        self.assertNotIn(TOOLS_INSTALLING_MESSAGE, message)

    async def test_isolated_outranks_tools_not_installed(self) -> None:
        message = await self._install(make_vm_home(isolated=1), tools_state="not_installed", pending=True)
        self.assertEqual(message, ISOLATED_MESSAGE)
        self.assertNotIn(TOOLS_INSTALLING_MESSAGE, message)
