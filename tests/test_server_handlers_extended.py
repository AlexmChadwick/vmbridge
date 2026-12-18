"""Additional MCP handler paths with mocked services for coverage."""

from __future__ import annotations

import contextlib
import os
import unittest
from types import SimpleNamespace
from unittest import mock

os.environ.setdefault("PARALLELS_MCP_NO_ELICIT", "1")

import parallels_mcp.services as services  # noqa: E402
from tests.prl_guard import patch_services_module  # noqa: E402

patch_services_module(services)

from parallels_mcp import server  # noqa: E402
from parallels_mcp.computer import Geometry, Shot  # noqa: E402
from parallels_mcp.gate import Target  # noqa: E402
from parallels_mcp.guest import GuestExecResult  # noqa: E402
from parallels_mcp.jobs import JobInfo, JobStartTimeout  # noqa: E402
from parallels_mcp.lifecycle import VmOperationResult  # noqa: E402
from parallels_mcp.policy import AgentControlError, Scope  # noqa: E402
from parallels_mcp.prl import PrlTimeoutError  # noqa: E402
from parallels_mcp.vm import VmStatus  # noqa: E402
from tests.test_server_bulk_handlers import BulkHandlerTests, CTX, _noop_heartbeat, target  # noqa: E402

UUID = "11111111-1111-1111-1111-111111111111"


class InputHandlerTests(unittest.IsolatedAsyncioTestCase):
    def services(self) -> SimpleNamespace:
        return BulkHandlerTests().services()

    async def test_click_scroll_drag_and_type_hit_the_computer_layer(self) -> None:
        svc = self.services()
        geometry = Geometry.fit(100, 100, 1920, 1080)
        with (
            mock.patch.object(server, "S", svc),
            mock.patch.object(server, "_require_live_guest", mock.AsyncMock()),
            mock.patch.object(server, "_geometry", mock.AsyncMock(return_value=geometry)),
        ):
            await server.vm_click(CTX, x=0.5, y=0.5, screenshot=False)
            svc.computer.click.assert_awaited()
            await server.vm_scroll(CTX, direction="down", x=0.5, y=0.5, amount=3, screenshot=False)
            svc.computer.scroll.assert_awaited()
            await server.vm_drag(CTX, from_x=0.1, from_y=0.1, to_x=0.2, to_y=0.2, screenshot=False)
            svc.computer.drag.assert_awaited()
            with mock.patch.object(server, "_type", mock.AsyncMock(return_value="keys")):
                gate = svc.gate
                gate.reply = mock.AsyncMock(return_value=SimpleNamespace(is_error=False))  # type: ignore[method-assign]
                await server.vm_type(CTX, text="hello", screenshot=False)
                server._type.assert_awaited_once()  # type: ignore[attr-defined]

    async def test_vm_wait_fixed_pause_reports_met(self) -> None:
        svc = self.services()
        gate = svc.gate

        @contextlib.asynccontextmanager
        async def audit_reply(*_a, **_k):
            yield SimpleNamespace(note=lambda *_n: None, ok=True, error=None)

        gate.audit = audit_reply  # type: ignore[method-assign]
        gate.reply = mock.AsyncMock(return_value=SimpleNamespace(is_error=False))  # type: ignore[method-assign]
        with (
            mock.patch.object(server, "S", svc),
            mock.patch.object(server, "_require_live_guest", mock.AsyncMock()),
            mock.patch.object(server.asyncio, "sleep", mock.AsyncMock()),
            mock.patch.object(server, "heartbeat", _noop_heartbeat),
        ):
            result = await server.vm_wait(CTX, seconds=1.0, screenshot=False)
        self.assertFalse(getattr(result, "is_error", False))
        gate.reply.assert_awaited()

    async def test_vm_wait_rejects_blank_until_window(self) -> None:
        svc = self.services()
        with mock.patch.object(server, "S", svc):
            with self.assertRaises(ValueError) as caught:
                await server.vm_wait(CTX, until_window="   ")
        self.assertIn("until_window", str(caught.exception).lower())

    async def test_vm_wait_until_change_surfaces_no_change(self) -> None:
        svc = self.services()
        svc.computer.wait_for_change = mock.AsyncMock(return_value=False)
        gate = svc.gate
        gate.reply = mock.AsyncMock(return_value=SimpleNamespace(is_error=False))  # type: ignore[method-assign]
        with (
            mock.patch.object(server, "S", svc),
            mock.patch.object(server, "_require_live_guest", mock.AsyncMock()),
            mock.patch.object(server, "heartbeat", _noop_heartbeat),
        ):
            await server.vm_wait(CTX, until_change=True, screenshot=False, timeout_s=1.0)
        gate.reply.assert_awaited()

    async def test_vm_screenshot_returns_image_metadata(self) -> None:
        svc = self.services()
        geometry = Geometry.fit(1280, 720, 1920, 1080)
        shot = Shot(b"png-bytes", "image/png", geometry, None, (1920, 1080), 0.0)
        svc.computer.steady_screenshot = mock.AsyncMock(return_value=shot)
        gate = svc.gate
        gate.reply = mock.AsyncMock(return_value=SimpleNamespace(is_error=False))  # type: ignore[method-assign]
        with (
            mock.patch.object(server, "S", svc),
            mock.patch.object(server, "_require_live_guest", mock.AsyncMock()),
        ):
            reply = await server.vm_screenshot(CTX)
        self.assertFalse(getattr(reply, "is_error", False))


class CommandHandlerTests(unittest.IsolatedAsyncioTestCase):
    def services(self) -> SimpleNamespace:
        return BulkHandlerTests().services()

    async def test_vm_run_sudo_delegates_to_secret_ops(self) -> None:
        svc = self.services()
        with (
            mock.patch.object(server, "S", svc),
            mock.patch.object(server, "heartbeat", _noop_heartbeat),
            mock.patch(
                "parallels_mcp.secret_ops.run_sudo",
                mock.AsyncMock(return_value={"ok": True, "stdout": "root", "stderr": "", "returncode": 0}),
            ),
        ):
            payload = await server.vm_run(CTX, command="id", sudo=True)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["vm"], "Ubuntu")

    async def test_vm_run_returns_bounded_output(self) -> None:
        svc = self.services()
        svc.jobs.run_bounded = mock.AsyncMock(
            return_value={"ok": True, "stdout": "done", "stderr": "", "returncode": 0}
        )
        with mock.patch.object(server, "S", svc), mock.patch.object(server, "heartbeat", _noop_heartbeat):
            payload = await server.vm_run(CTX, command="echo hi", timeout_s=5)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["vm"], "Ubuntu")

    async def test_vm_run_background_returns_job_id(self) -> None:
        svc = self.services()
        info = JobInfo(id="job-1", vm="Ubuntu", uuid=UUID, command="sleep 9", started_at="2020-01-01T00:00:00Z", guest_dir="/tmp/jobs")
        svc.jobs.start = mock.AsyncMock(return_value=info)
        with mock.patch.object(server, "S", svc):
            payload = await server.vm_run(CTX, command="sleep 9", background=True)
        self.assertTrue(payload["background"])
        self.assertEqual(payload["job"]["id"], "job-1")

    async def test_vm_run_background_start_timeout_is_reported(self) -> None:
        svc = self.services()
        info = JobInfo(id="job-2", vm="Ubuntu", uuid=UUID, command="sleep 9", started_at="2020-01-01T00:00:00Z", guest_dir="/tmp/jobs")
        svc.jobs.start = mock.AsyncMock(side_effect=JobStartTimeout("slow", info))
        with mock.patch.object(server, "S", svc):
            payload = await server.vm_run(CTX, command="sleep 9", background=True)
        self.assertFalse(payload["ok"])
        self.assertIn("vm_job_status", payload["next"])

    async def test_vm_exec_passes_argv_to_guest(self) -> None:
        svc = self.services()
        svc.guest.execute = mock.AsyncMock(
            return_value=GuestExecResult(
                vm=UUID,
                uuid=UUID,
                command=["git", "status"],
                returncode=0,
                ok=True,
                stdout="clean",
                stderr="",
            )
        )
        with mock.patch.object(server, "S", svc), mock.patch.object(server, "heartbeat", _noop_heartbeat):
            result = await server.vm_exec(CTX, command=["git", "status"])
        self.assertEqual(result.stdout, "clean")
        self.assertEqual(result.vm, "Ubuntu")

    async def test_vm_clipboard_read_returns_text(self) -> None:
        svc = self.services()
        svc.clipboard.get = mock.AsyncMock(return_value="from-guest")
        with mock.patch.object(server, "S", svc):
            payload = await server.vm_clipboard(CTX)
        self.assertEqual(payload["text"], "from-guest")


class PowerAndErrorTests(unittest.IsolatedAsyncioTestCase):
    def services(self) -> SimpleNamespace:
        return BulkHandlerTests().services()

    async def test_vm_start_wait_ready_timeout_extends_message(self) -> None:
        svc = self.services()
        svc.lifecycle.wait_ready = mock.AsyncMock(side_effect=PrlTimeoutError("guest did not answer"))
        with mock.patch.object(server, "S", svc), mock.patch.object(server, "heartbeat", _noop_heartbeat):
            result = await server.vm_start(CTX, wait=True, timeout_s=120)
        self.assertIn("wait", result.message.lower())

    async def test_inside_agent_cannot_stop_from_guest_scope(self) -> None:
        inside = Target(uuid=UUID, name="Ubuntu", scope=Scope("inside", vm_uuid=UUID), client="test")  # type: ignore[arg-type]
        svc = self.services()
        svc.gate.target = mock.AsyncMock(return_value=inside)  # type: ignore[method-assign]
        with mock.patch.object(server, "S", svc):
            with self.assertRaises(AgentControlError) as caught:
                await server.vm_stop(CTX, vm="Ubuntu")
        self.assertIn("shut it down", str(caught.exception).lower())


class WaitOcrTests(unittest.IsolatedAsyncioTestCase):
    def services(self) -> SimpleNamespace:
        return BulkHandlerTests().services()

    async def test_vm_wait_until_text_stops_when_ocr_finds_a_match(self) -> None:
        svc = self.services()
        geometry = Geometry.fit(10, 10, 100, 100)
        svc.gate.reply = mock.AsyncMock(return_value=SimpleNamespace(is_error=False))  # type: ignore[method-assign]
        with (
            mock.patch.object(server, "S", svc),
            mock.patch.object(server, "_require_live_guest", mock.AsyncMock()),
            mock.patch.object(server, "_ocr", mock.AsyncMock(return_value=(geometry, [{"text": "Save"}]))),
            mock.patch.object(server, "heartbeat", _noop_heartbeat),
            mock.patch.object(server.asyncio, "sleep", mock.AsyncMock()),
        ):
            result = await server.vm_wait(CTX, until_text="Save", screenshot=False, timeout_s=2.0)
        self.assertFalse(getattr(result, "is_error", False))


class HelperErrorTests(unittest.TestCase):
    def test_step_error_names_the_failing_action(self) -> None:
        message = server._step_error(2, "click", ValueError("bad coords."), ["move"])
        self.assertIn("Step 2", message)
        self.assertIn("click", message)
        self.assertIn("move", message)

    def test_transient_runtime_error_becomes_tool_error(self) -> None:
        message = str(server._anticipated(RuntimeError("virtual machine is busy")))
        self.assertIn("temporarily busy", message.lower())

    def test_timeout_error_surfaces_through_anticipated(self) -> None:
        message = str(server._anticipated(TimeoutError("deadline")))
        self.assertIn("deadline", message)


if __name__ == "__main__":
    unittest.main()
