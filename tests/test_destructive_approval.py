"""Force stop and snapshot revert wait for a person when the VM asks."""

import os
import tempfile
import unittest
from unittest import mock

if "PARALLELS_MCP_HOME" not in os.environ:
    os.environ["PARALLELS_MCP_HOME"] = tempfile.mkdtemp(prefix="pmcp-test-approve-")
os.environ.setdefault("PARALLELS_MCP_NO_ELICIT", "1")

from parallels_mcp.gate import Target
from parallels_mcp.lifecycle import VmOperationResult
from parallels_mcp.policy import AgentControlError, Scope
from parallels_mcp.snapshots import SnapshotOperationResult


UUID = "11111111-1111-1111-1111-111111111111"


class DestructiveApprovalWiringTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        from parallels_mcp import server

        self.server = server
        self.order: list[object] = []
        self.target = Target(uuid=UUID, name="Ubuntu Dev", scope=Scope("mac"), client="claude-code")

        async def fake_target(*_args, **_kwargs):
            self.order.append("target")
            return self.target

        def require(got: Target, consent: object, what: str) -> None:
            self.order.append(("approval", what, getattr(getattr(consent, "data", None), "decision", None)))

        async def fake_stop(uuid: str, force: bool = False) -> VmOperationResult:
            self.order.append(("stop", force))
            return VmOperationResult(vm=uuid, uuid=uuid, action="stop", message="stopped")

        async def fake_revert(uuid: str, snapshot: str | None = None) -> SnapshotOperationResult:
            self.order.append(("revert", snapshot))
            return SnapshotOperationResult(vm=uuid, uuid=uuid, action="snapshot_revert", snapshot_id="snap-1", message="reverted")

        async def fake_native(*_args, **_kwargs):
            return None

        self.patches = [
            mock.patch.object(server.S.gate, "target", fake_target),
            mock.patch.object(server.S.gate, "require_destructive_approval", require),
            mock.patch.object(server.S.lifecycle, "stop", fake_stop),
            mock.patch.object(server.S.snapshots, "revert", fake_revert),
            mock.patch.object(server.S.native, "call", fake_native),
            mock.patch.object(server.S.computer, "forget"),
            mock.patch.object(server.agent_notes_store, "add_note"),
        ]
        for patch in self.patches:
            patch.start()
        self.addCleanup(lambda: [patch.stop() for patch in self.patches])

    async def test_a_graceful_stop_does_not_ask(self) -> None:
        await self.server.vm_stop(object(), vm="Ubuntu Dev", force=False)
        self.assertEqual(self.order, ["target", ("stop", False)])

    async def test_a_force_stop_asks_before_the_plug_is_pulled(self) -> None:
        await self.server.vm_stop(object(), vm="Ubuntu Dev", force=True)
        self.assertEqual(self.order, ["target", ("approval", "force stop", None), ("stop", True)])

    async def test_a_refusal_does_not_stop_the_vm(self) -> None:
        def refuse(*_args: object) -> None:
            raise AgentControlError("Ubuntu Dev asks for approval before destructive actions (force stop).")

        with mock.patch.object(self.server.S.gate, "require_destructive_approval", refuse):
            with self.assertRaises(AgentControlError):
                await self.server.vm_stop(object(), vm="Ubuntu Dev", force=True)
        self.assertNotIn(("stop", True), self.order)

    async def test_a_revert_asks_before_it_discards_state(self) -> None:
        await self.server.snapshot_revert(object(), confirm=True, vm="Ubuntu Dev", snapshot="yesterday")
        self.assertEqual(self.order[0], "target")
        self.assertEqual(self.order[1], ("approval", "revert to a snapshot", None))
        self.assertEqual(self.order[2], ("revert", "yesterday"))
