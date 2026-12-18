"""Server helpers, error mapping, and handler behavior with mocked services."""

from __future__ import annotations

import asyncio
import contextlib
import os
import shutil
import tempfile
import unittest
from types import SimpleNamespace
from typing import Any
from unittest import mock

os.environ.setdefault("PARALLELS_MCP_NO_ELICIT", "1")

import parallels_mcp.services as services  # noqa: E402
from tests.prl_guard import patch_services_module  # noqa: E402

patch_services_module(services)

from mcp.server.mcpserver.exceptions import ToolError  # noqa: E402

from parallels_mcp import server  # noqa: E402
from parallels_mcp.computer import Geometry  # noqa: E402
from parallels_mcp.gate import Target  # noqa: E402
from parallels_mcp.guest import GuestExecResult  # noqa: E402
from parallels_mcp.policy import AgentControlError, MAC, Scope  # noqa: E402
from parallels_mcp.prl import CommandResult, PrlCommandError, PrlTimeoutError  # noqa: E402
from parallels_mcp.lifecycle import VmOperationResult  # noqa: E402
from parallels_mcp.vm import VmStatus  # noqa: E402

UUID = "11111111-1111-1111-1111-111111111111"
CTX = object()


def _target(**kwargs: Any) -> Target:
    defaults = {"uuid": UUID, "name": "Ubuntu", "scope": MAC, "client": "test"}
    defaults.update(kwargs)
    return Target(**defaults)  # type: ignore[arg-type]


class GateStub:
    def __init__(self) -> None:
        self.audit_notes: list[Any] = []

    async def target(self, ctx: Any, vm: Any, capability: str, **kwargs: Any) -> Target:
        return _target()

    def require(self, *_args: Any, **_kwargs: Any) -> None:
        return None

    @contextlib.asynccontextmanager
    async def audit(self, *_args: Any, **_kwargs: Any):
        span = SimpleNamespace(note=lambda value: self.audit_notes.append(value), ok=True, error=None)
        yield span

    async def reply(self, *_args: Any, **kwargs: Any):
        reply = SimpleNamespace(is_error=kwargs.get("is_error", False))
        reply.__str__ = lambda: "reply"  # type: ignore[method-assign]
        return reply

    def max_size(self) -> tuple[int, int]:
        return (1280, 720)

    def scope(self, ctx: Any):
        return MAC


class AnticipatedErrorMappingTests(unittest.TestCase):
    def test_prl_failures_use_friendly_text(self) -> None:
        result = CommandResult(
            args=("prlctl", "start", UUID),
            returncode=255,
            stdout="",
            stderr="The virtual machine is busy",
        )
        message = str(server._anticipated(PrlCommandError(result)))
        self.assertIn("temporarily busy", message.lower())

    def test_guest_permission_denied_is_actionable(self) -> None:
        message = str(server._anticipated(RuntimeError("Permission denied writing /etc/hosts")))
        self.assertIn("Permission denied in the guest", message)

    def test_other_runtime_errors_pass_their_text(self) -> None:
        message = str(server._anticipated(RuntimeError("The VM is not running")))
        self.assertIn("not running", message)

    def test_busy_stderr_maps_to_the_transient_sentence(self) -> None:
        """Changing friendly_error to drop transient detection should break this assertion."""
        result = CommandResult(args=("prlctl", "x"), returncode=1, stdout="", stderr="virtual machine is busy")
        message = str(server._anticipated(PrlCommandError(result)))
        self.assertIn("temporarily busy", message.lower())


class BootUptimeTests(unittest.IsolatedAsyncioTestCase):
    async def test_a_stopped_vm_keeps_uptime_empty(self) -> None:
        status = VmStatus(uuid=UUID, name="Ubuntu", status="stopped")
        updated = await server._with_boot_uptime(status)
        self.assertIsNone(updated.uptime_seconds)

    async def test_a_running_linux_guest_uptime_is_parsed(self) -> None:
        status = VmStatus(uuid=UUID, name="Ubuntu", status="running", os_family="linux")
        guest = mock.AsyncMock(
            execute=mock.AsyncMock(
                return_value=GuestExecResult(
                    vm=UUID,
                    uuid=UUID,
                    command=["sh"],
                    returncode=0,
                    ok=True,
                    stdout="42\n",
                    stderr="",
                )
            )
        )
        with mock.patch.object(server, "S", SimpleNamespace(guest=guest)):
            updated = await server._with_boot_uptime(status)
        self.assertEqual(updated.uptime_seconds, 42)


class VmActBehaviorTests(unittest.IsolatedAsyncioTestCase):
    async def test_a_missing_coordinate_stops_with_a_named_step(self) -> None:
        gate = GateStub()
        geometry = Geometry.fit(100, 100, 1920, 1080)
        services = SimpleNamespace(
            gate=gate,
            computer=SimpleNamespace(
                click=mock.AsyncMock(),
                display_info=mock.AsyncMock(return_value={"width": 1920, "height": 1080}),
            ),
        )
        with mock.patch.object(server, "S", services), mock.patch.object(server, "_require_live_guest", mock.AsyncMock()), mock.patch.object(
            server, "_geometry", mock.AsyncMock(return_value=geometry)
        ):
            result = await server.vm_act(CTX, [server.Action(action="click", x=None, y=10)])  # type: ignore[call-arg]
        self.assertTrue(getattr(result, "is_error", False))

    async def test_an_inside_agent_cannot_write_arbitrary_mac_paths(self) -> None:
        inside = _target(scope=Scope("inside", vm_uuid=UUID))
        gate = GateStub()
        gate.target = mock.AsyncMock(return_value=inside)  # type: ignore[method-assign]
        with mock.patch.object(server, "S", SimpleNamespace(gate=gate)):
            with self.assertRaises(AgentControlError):
                await server.vm_copy_from_guest(CTX, guest_path="/tmp/x", host_path="/tmp/out")


class HelperLogicTests(unittest.TestCase):
    def test_tools_current_compares_the_leading_version_components(self) -> None:
        self.assertTrue(server._tools_current("11.5.0", "11.5.0"))
        self.assertFalse(server._tools_current("12.0.0", "11.9.9"))
        self.assertFalse(server._tools_current(None, "11.0"))

    def test_grid_sentence_describes_the_screenshot_size(self) -> None:
        geometry = Geometry.fit(100, 50, 800, 600)
        self.assertIn("100×50", server._grid_sentence(geometry))


class RequireLiveGuestTests(unittest.IsolatedAsyncioTestCase):
    async def test_input_on_a_paused_vm_is_refused(self) -> None:
        target = _target()
        status = VmStatus(uuid=UUID, name="Ubuntu", status="paused")
        vms = SimpleNamespace(status=mock.AsyncMock(return_value=status))
        from parallels_mcp.computer import ComputerError

        with mock.patch.object(server, "S", SimpleNamespace(vms=vms)):
            with self.assertRaises(ComputerError) as caught:
                await server._require_live_guest(target)
        self.assertIn("paused", str(caught.exception))


class HandlerSmokeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.gate = GateStub()
        self.inventory = [
            SimpleNamespace(uuid=UUID, name="Ubuntu", status="running", os="ubuntu", os_family="linux", ip_address="10.0.0.2", guest_tools_state="installed")
        ]

    async def test_vm_list_respects_mac_scope(self) -> None:
        foreign = "22222222-2222-2222-2222-222222222222"
        ubuntu = self.inventory[0]
        windows = SimpleNamespace(
            uuid=foreign,
            name="Windows",
            status="stopped",
            os="win-11",
            os_family="windows",
            ip_address=None,
            guest_tools_state="installed",
        )
        services = SimpleNamespace(
            gate=self.gate,
            vms=SimpleNamespace(inventory=mock.AsyncMock(return_value=[ubuntu, windows])),
            policy=SimpleNamespace(describe=lambda _uuid: {"exec": True}),
        )
        with mock.patch.object(server, "S", services):
            mac_rows = await server.vm_list(CTX)
        self.assertEqual([row["name"] for row in mac_rows], ["Ubuntu", "Windows"])

        inside = Scope("inside", vm_uuid=UUID)
        inside_gate = GateStub()
        inside_gate.scope = lambda _ctx: inside  # type: ignore[method-assign]
        inside_services = SimpleNamespace(
            gate=inside_gate,
            vms=services.vms,
            policy=services.policy,
        )
        with mock.patch.object(server, "S", inside_services):
            inside_rows = await server.vm_list(CTX)
        self.assertEqual([row["uuid"] for row in inside_rows], [UUID])
        self.assertEqual(inside_rows[0]["name"], "Ubuntu")
        self.assertNotIn(foreign, [row["uuid"] for row in inside_rows])

    async def test_vm_clipboard_set_returns_method(self) -> None:
        services = SimpleNamespace(
            gate=self.gate,
            clipboard=SimpleNamespace(set=mock.AsyncMock(return_value="wl-copy")),
        )
        with mock.patch.object(server, "S", services):
            result = await server.vm_clipboard(CTX, text="hi")
        self.assertEqual(result, {"set": True, "method": "wl-copy"})

    async def test_vm_set_resolution_rejects_absurd_dimensions(self) -> None:
        with self.assertRaises(ValueError) as caught:
            await server.vm_set_resolution(CTX, width=0, height=1080)
        self.assertIn("7680", str(caught.exception))

    async def test_power_refuses_inside_shutdown(self) -> None:
        inside = _target(scope=Scope("inside", vm_uuid=UUID))
        services = SimpleNamespace(gate=SimpleNamespace(target=mock.AsyncMock(return_value=inside)))
        with mock.patch.object(server, "S", services):
            with self.assertRaises(AgentControlError):
                await server._power(CTX, "Ubuntu", "stop", mock.AsyncMock())

    async def test_vm_copy_to_guest_requires_paths(self) -> None:
        gate = GateStub()
        with mock.patch.object(server, "S", SimpleNamespace(gate=gate)):
            with self.assertRaises(ValueError) as caught:
                await server.vm_copy_to_guest(CTX, host_path="", guest_path="")
        self.assertIn("host_path", str(caught.exception))

    async def test_vm_suspend_delegates_to_lifecycle(self) -> None:
        gate = GateStub()
        lifecycle = SimpleNamespace(
            suspend=mock.AsyncMock(
                return_value=VmOperationResult(vm="Ubuntu", uuid=UUID, action="suspend", message="ok", ip_address=None, ok=True)
            )
        )
        services = SimpleNamespace(
            gate=gate,
            lifecycle=lifecycle,
            computer=SimpleNamespace(forget=mock.Mock()),
            native=SimpleNamespace(call=mock.AsyncMock()),
            guest=SimpleNamespace(clear_tools_install=mock.Mock()),
        )
        with mock.patch.object(server, "S", services):
            result = await server.vm_suspend(CTX, vm="Ubuntu")
        self.assertEqual(result.action, "suspend")

    async def test_vm_act_can_complete_a_move_and_wait(self) -> None:
        gate = GateStub()
        geometry = Geometry.fit(200, 100, 1920, 1080)
        computer = SimpleNamespace(
            click=mock.AsyncMock(),
            move=mock.AsyncMock(),
            display_info=mock.AsyncMock(return_value={"width": 1920, "height": 1080}),
        )
        services = SimpleNamespace(gate=gate, computer=computer)
        actions = [server.Action(action="move", x=10, y=20), server.Action(action="wait", seconds=0.01)]  # type: ignore[call-arg]
        with (
            mock.patch.object(server, "S", services),
            mock.patch.object(server, "_require_live_guest", mock.AsyncMock()),
            mock.patch.object(server, "_geometry", mock.AsyncMock(return_value=geometry)),
            mock.patch.object(server.asyncio, "sleep", mock.AsyncMock()),
        ):
            reply = await server.vm_act(CTX, actions, screenshot=False)
        self.assertFalse(getattr(reply, "is_error", False))
        computer.move.assert_awaited_once()


class AgentStatusCoverageTests(unittest.IsolatedAsyncioTestCase):
    async def test_a_stopped_vm_explains_why_screen_and_commands_are_off(self) -> None:
        gate = GateStub()
        status = VmStatus(uuid=UUID, name="Ubuntu", status="stopped", os_family="linux", guest_tools_state="installed")
        services = SimpleNamespace(
            gate=gate,
            vms=SimpleNamespace(status=mock.AsyncMock(return_value=status)),
            policy=SimpleNamespace(describe=mock.Mock(return_value={"admin_exec": True})),
            guest=SimpleNamespace(tools_install_pending=mock.Mock(return_value=False)),
            computer=SimpleNamespace(_grid={}),
            jobs=SimpleNamespace(list=mock.Mock(return_value=[])),
        )
        with (
            mock.patch.object(server, "S", services),
            mock.patch.object(server, "keychain", SimpleNamespace(has_password=mock.AsyncMock(return_value=False))),
            mock.patch.object(server, "agent_notes_store", SimpleNamespace(read_notes=mock.Mock(return_value=[]))),
        ):
            report = await server.agent_status(CTX)
        self.assertFalse(report["screen"]["available"])
        self.assertIn("vm_start", report["hints"][0])

    async def test_a_running_linux_guest_reports_screen_and_commands(self) -> None:
        from parallels_mcp.guest import GuestSession

        gate = GateStub()
        status = VmStatus(
            uuid=UUID,
            name="Ubuntu",
            status="running",
            os_family="linux",
            guest_tools_state="installed",
            ip_address="10.0.0.2",
        )
        session = GuestSession(user="dev", uid=1000, home="/home/dev", signed_in=True)
        geometry = Geometry.fit(1280, 720, 1920, 1080)
        services = SimpleNamespace(
            gate=gate,
            vms=SimpleNamespace(status=mock.AsyncMock(return_value=status)),
            policy=SimpleNamespace(describe=mock.Mock(return_value={"admin_exec": True, "signin_user": "dev"})),
            guest=SimpleNamespace(
                tools_install_pending=mock.Mock(return_value=False),
                session=mock.AsyncMock(return_value=session),
            ),
            computer=SimpleNamespace(
                display_info=mock.AsyncMock(return_value={"width": 1920, "height": 1080, "sliding_mouse": True, "dynamic_resolution": False}),
                _grid={},
            ),
            jobs=SimpleNamespace(list=mock.Mock(return_value=[1, 2])),
        )
        with (
            mock.patch.object(server, "S", services),
            mock.patch.object(server, "_guest_layout_and_name", mock.AsyncMock(return_value=("US", "ubuntu-lab"))),
            mock.patch.object(server, "_with_boot_uptime", mock.AsyncMock(return_value=status)),
            mock.patch.object(server, "keychain", SimpleNamespace(has_password=mock.AsyncMock(return_value=True))),
            mock.patch.object(server, "agent_notes_store", SimpleNamespace(read_notes=mock.Mock(return_value=[{"text": "note"}]))),
        ):
            report = await server.agent_status(CTX)
        self.assertTrue(report["screen"]["available"])
        self.assertEqual(report["commands"]["runs_as"], "dev")
        self.assertEqual(report["background_jobs"], 2)
        self.assertEqual(report["computer_name"], "ubuntu-lab")


class MoreHandlerTests(unittest.IsolatedAsyncioTestCase):
    async def test_vm_mouse_move_without_coordinates_is_rejected(self) -> None:
        gate = GateStub()
        geometry = Geometry.fit(100, 100, 1920, 1080)
        services = SimpleNamespace(
            gate=gate,
            computer=SimpleNamespace(move=mock.AsyncMock(), button=mock.AsyncMock()),
        )
        with (
            mock.patch.object(server, "S", services),
            mock.patch.object(server, "_require_live_guest", mock.AsyncMock()),
            mock.patch.object(server, "_geometry", mock.AsyncMock(return_value=geometry)),
        ):
            with self.assertRaises(ValueError) as caught:
                await server.vm_mouse(CTX, action="move", vm="Ubuntu")
        self.assertIn("x and y", str(caught.exception).lower())

    async def test_vm_key_rejects_empty_key_list(self) -> None:
        gate = GateStub()
        services = SimpleNamespace(
            gate=gate,
            vms=SimpleNamespace(os_family=mock.AsyncMock(return_value="linux")),
            computer=SimpleNamespace(press=mock.AsyncMock()),
        )
        with (
            mock.patch.object(server, "S", services),
            mock.patch.object(server, "_require_live_guest", mock.AsyncMock()),
        ):
            with self.assertRaises(ValueError) as caught:
                await server.vm_key(CTX, keys=[], vm="Ubuntu")
        self.assertIn("keys", str(caught.exception).lower())


class ToolInputSchemaTests(unittest.TestCase):
    def test_unknown_tool_arguments_are_rejected(self) -> None:
        with self.assertRaises(ToolError) as caught:
            asyncio.run(server.mcp.call_tool("vm_stop", {"vm": "Ubuntu", "force_stop": True}))
        message = str(caught.exception)
        self.assertIn("Unknown argument", message)
        self.assertIn("force", message)

    def test_every_registered_tool_exposes_a_non_empty_description(self) -> None:
        tools = {t.name: t for t in asyncio.run(server.mcp.list_tools())}
        for name in sorted(tools):
            self.assertTrue(tools[name].description, name)


if __name__ == "__main__":
    unittest.main()
