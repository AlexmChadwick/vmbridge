"""Force stop, restart, and snapshot revert take an undo snapshot before they run."""

import os
import unittest
from unittest import mock

os.environ.setdefault("PARALLELS_MCP_NO_ELICIT", "1")

from parallels_mcp.gate import Target
from parallels_mcp.lifecycle import VmOperationResult
from parallels_mcp.policy import Scope
from parallels_mcp.snapshots import SnapshotOperationResult


UUID = "11111111-1111-1111-1111-111111111111"


def target() -> Target:
    return Target(uuid=UUID, name="Ubuntu Dev", scope=Scope("mac"), client=None)


class DestructiveCheckpointWiringTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        from parallels_mcp import server

        self.server = server
        self.order: list[object] = []
        self.target = target()

        async def fake_target(*_args, **_kwargs):
            self.order.append("target")
            return self.target

        async def fake_checkpoint(got: Target, reason: str) -> None:
            self.order.append(("checkpoint", reason))
            self.assertIs(got, self.target)

        async def fake_stop(uuid: str, force: bool = False) -> VmOperationResult:
            self.order.append(("stop", force))
            return VmOperationResult(vm=uuid, uuid=uuid, action="stop", message="stopped")

        async def fake_restart(uuid: str) -> VmOperationResult:
            self.order.append("restart")
            return VmOperationResult(vm=uuid, uuid=uuid, action="restart", message="restarted")

        async def fake_revert(uuid: str, snapshot: str | None = None) -> SnapshotOperationResult:
            self.order.append(("revert", snapshot))
            return SnapshotOperationResult(vm=uuid, uuid=uuid, action="snapshot_revert", snapshot_id="snap-1", message="reverted")

        async def fake_native(*_args, **_kwargs):
            return None

        self.patches = [
            mock.patch.object(server.S.gate, "target", fake_target),
            mock.patch.object(server.S.gate, "checkpoint_before_destructive", fake_checkpoint),
            mock.patch.object(server.S.lifecycle, "stop", fake_stop),
            mock.patch.object(server.S.lifecycle, "restart", fake_restart),
            mock.patch.object(server.S.snapshots, "revert", fake_revert),
            mock.patch.object(server.S.native, "call", fake_native),
            mock.patch.object(server.S.computer, "forget"),
            mock.patch.object(server.agent_notes_store, "add_note"),
        ]
        for patch in self.patches:
            patch.start()
        self.addCleanup(lambda: [patch.stop() for patch in self.patches])

    async def test_a_graceful_stop_does_not_snapshot(self) -> None:
        await self.server.vm_stop(object(), vm="Ubuntu Dev", force=False)
        self.assertEqual(self.order, ["target", ("stop", False)])

    async def test_a_force_stop_snapshots_before_the_plug_is_pulled(self) -> None:
        await self.server.vm_stop(object(), vm="Ubuntu Dev", force=True)
        self.assertEqual(self.order, ["target", ("checkpoint", "force stop"), ("stop", True)])

    async def test_a_restart_snapshots_first(self) -> None:
        await self.server.vm_restart(object(), vm="Ubuntu Dev")
        self.assertEqual(self.order, ["target", ("checkpoint", "restart"), "restart"])

    async def test_a_revert_snapshots_before_it_discards_state(self) -> None:
        await self.server.snapshot_revert(object(), confirm=True, vm="Ubuntu Dev", snapshot="yesterday")
        self.assertEqual(self.order[0], "target")
        self.assertEqual(self.order[1], ("checkpoint", "snapshot revert"))
        self.assertEqual(self.order[2], ("revert", "yesterday"))

    async def test_a_failed_checkpoint_does_not_revert(self) -> None:
        async def fail(_target: Target, _reason: str) -> None:
            raise RuntimeError("disk full")

        with mock.patch.object(self.server.S.gate, "checkpoint_before_destructive", fail):
            with self.assertRaises(RuntimeError):
                await self.server.snapshot_revert(object(), confirm=True, vm="Ubuntu Dev")
        self.assertNotIn(("revert", None), self.order)
