"""Behavior checks for VM lifecycle, snapshot and clone error paths."""

from __future__ import annotations

import asyncio
import unittest
from types import SimpleNamespace
from typing import Any

from parallels_mcp.lifecycle import VmLifecycle
from parallels_mcp.manage import VmManagementService
from parallels_mcp.prl import CommandResult, PrlCommandError
from parallels_mcp.snapshots import SnapshotService
from parallels_mcp.vm import VmService

from tests.test_lifecycle import BootingGuest, UUID


class FakeList:
    def __init__(self, *, snapshots: dict | None = None) -> None:
        self.snapshots = snapshots or {}

    async def __call__(self, *args: str, timeout: float) -> Any:
        if args == ("list", "-a", "-j"):
            return [{"uuid": UUID, "name": "Ubuntu", "status": "running"}]
        if args == ("list", "-i", "-j", UUID):
            return [{"uuid": UUID, "name": "Ubuntu", "status": "running", "os": "ubuntu"}]
        if args == ("snapshot-list", UUID, "-j"):
            return self.snapshots
        raise AssertionError(args)


class FailingRunner:
    def __init__(self, returncode: int = 1, stderr: str = "failed") -> None:
        self.stderr = stderr
        self.returncode = returncode
        self.calls: list[tuple[str, ...]] = []

    async def __call__(self, *args: str, timeout: float, stdin: str | None = None) -> CommandResult:
        self.calls.append(args)
        return CommandResult(
            args=("prlctl", *args),
            returncode=self.returncode,
            stdout="",
            stderr=self.stderr,
        )


class LifecyclePowerErrorTests(unittest.IsolatedAsyncioTestCase):
    class _Vms:
        async def resolve(self, vm: str) -> str:
            return UUID

        async def status(self, vm: str) -> Any:
            return SimpleNamespace(status="stopped", os="ubuntu", name="Ubuntu", ip_addresses=[])

        async def os_family(self, vm: str) -> str:
            return "linux"

    async def test_start_reports_when_prlctl_refuses(self) -> None:
        runner = FailingRunner(stderr="Unable to perform this action")
        lifecycle = VmLifecycle(self._Vms(), BootingGuest([]), runner)  # type: ignore[arg-type]
        with self.assertRaises(PrlCommandError) as caught:
            await lifecycle.start("Ubuntu")
        self.assertIn("Unable", str(caught.exception))
        self.assertEqual(runner.calls[0][0], "start")

    async def test_start_names_the_state_when_power_succeeds_but_the_guest_is_not_running(self) -> None:
        class Vms(self._Vms):
            _state = "starting"

            async def status(self, vm: str) -> Any:
                return SimpleNamespace(status=self._state, os="ubuntu", name="Ubuntu", ip_addresses=[])

        async def runner(*args: str, timeout: float, stdin: str | None = None) -> CommandResult:
            return CommandResult(
                args=("prlctl", *args),
                returncode=0,
                stdout="The VM has been successfully started.",
                stderr="",
            )

        lifecycle = VmLifecycle(Vms(), BootingGuest([]), runner)  # type: ignore[arg-type]
        result = await lifecycle.start("Ubuntu")
        self.assertIn("starting", result.message.lower())
        self.assertIn("start initiated", result.message.lower())


class SnapshotBehaviorErrorTests(unittest.TestCase):
    def test_create_surfaces_a_failed_prlctl_call(self) -> None:
        runner = FailingRunner(stderr="snapshot failed")
        service = SnapshotService(VmService(FakeList()), json_runner=FakeList(), runner=runner)
        with self.assertRaises(PrlCommandError):
            asyncio.run(service.create("Ubuntu", "checkpoint"))
        self.assertEqual(runner.calls[0][0], "snapshot")

    def test_revert_without_snapshots_says_so(self) -> None:
        service = SnapshotService(VmService(FakeList()), json_runner=FakeList(snapshots={}), runner=FailingRunner())
        with self.assertRaises(RuntimeError) as caught:
            asyncio.run(service.revert("Ubuntu"))
        self.assertIn("no snapshots", str(caught.exception).lower())

    def test_revert_rejects_an_ambiguous_snapshot_name(self) -> None:
        payload = {
            "{aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa}": {
                "name": "dup",
                "date": "2026-01-01",
                "current": False,
                "parent": "",
            },
            "{bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb}": {
                "name": "dup",
                "date": "2026-01-02",
                "current": False,
                "parent": "",
            },
        }
        service = SnapshotService(VmService(FakeList()), json_runner=FakeList(snapshots=payload), runner=FailingRunner())
        with self.assertRaises(RuntimeError) as caught:
            asyncio.run(service.revert("Ubuntu", "dup"))
        self.assertIn("not uniquely found", str(caught.exception))

    def test_delete_surfaces_a_failed_prlctl_call(self) -> None:
        snaps = {
            "{aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa}": {
                "name": "clean",
                "date": "2026-01-01",
                "current": True,
                "parent": "",
            }
        }
        runner = FailingRunner(stderr="cannot delete")
        service = SnapshotService(VmService(FakeList()), json_runner=FakeList(snapshots=snaps), runner=runner)
        with self.assertRaises(PrlCommandError):
            asyncio.run(service.delete("Ubuntu", "clean"))
        self.assertEqual(runner.calls[0][0], "snapshot-delete")


class CloneBehaviorErrorTests(unittest.TestCase):
    def test_clone_surfaces_a_failed_prlctl_call(self) -> None:
        runner = FailingRunner(stderr="clone failed")
        service = VmManagementService(VmService(FakeList()), runner)  # type: ignore[arg-type]
        with self.assertRaises(PrlCommandError) as caught:
            asyncio.run(service.clone("Ubuntu", "Ubuntu-copy"))
        self.assertIn("clone failed", str(caught.exception))
        self.assertEqual(runner.calls[0][0], "clone")


if __name__ == "__main__":
    unittest.main()
