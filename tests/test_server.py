import asyncio
import atexit
import os
import shutil
import tempfile
import unittest
from typing import Any

if "PARALLELS_MCP_HOME" not in os.environ:
    _HOME = tempfile.mkdtemp(prefix="pmcp-test-home-")
    os.environ["PARALLELS_MCP_HOME"] = _HOME
    atexit.register(shutil.rmtree, _HOME, ignore_errors=True)
os.environ.setdefault("PARALLELS_MCP_NO_ELICIT", "1")

from mcp.server.mcpserver.exceptions import ToolError  # noqa: E402

from parallels_mcp.server import mcp  # noqa: E402


ORIGINAL_TOOLS = {
    "vm_list",
    "vm_status",
    "vm_start",
    "vm_stop",
    "vm_suspend",
    "vm_wait_ready",
    "vm_exec",
    "vm_screenshot",
    "vm_send_keys",
    "vm_copy_to_guest",
    "vm_copy_from_guest",
    "vm_share_folder",
    "vm_unshare_folder",
    "vm_clone",
    "vm_delete",
    "vm_set_headless",
    "vm_set_network_condition",
    "vm_optimize_windows",
    "vm_doctor",
    "vm_changelog",
    "snapshot_list",
    "snapshot_create",
    "snapshot_revert",
    "snapshot_delete",
}

PARITY_TOOLS = {
    "agent_status",
    "vm_click",
    "vm_click_text",
    "vm_mouse",
    "vm_drag",
    "vm_scroll",
    "vm_type",
    "vm_key",
    "vm_act",
    "vm_read_screen",
    "vm_find_text",
    "vm_wait",
    "vm_set_resolution",
    "vm_sign_in",
    "vm_run",
    "vm_job_status",
    "vm_job_stop",
    "vm_job_list",
    "vm_job_prune",
    "vm_read_file",
    "vm_write_file",
    "vm_list_dir",
    "vm_send_to_mac",
    "vm_clipboard",
    "vm_windows",
    "vm_open",
    "vm_find_files",
    "vm_cursor",
    "vm_pause",
    "vm_log",
    "vm_resume",
    "vm_restart",
    "agent_notes",
    "vm_configure",
    "vm_port_forward",
    "vm_install_tools",
}


class ServerRegistrationTests(unittest.TestCase):
    def tools(self):
        return {tool.name: tool for tool in asyncio.run(mcp.list_tools())}

    def test_keeps_every_original_tool(self) -> None:
        missing = ORIGINAL_TOOLS - set(self.tools())
        self.assertFalse(missing, f"original tools removed: {missing}")

    def test_registers_parity_tools(self) -> None:
        missing = PARITY_TOOLS - set(self.tools())
        self.assertFalse(missing, f"missing tools: {missing}")

    def test_descriptions_fit_claude_code_limit(self) -> None:
        for name, tool in self.tools().items():
            self.assertLessEqual(len(tool.description or ""), 2048, f"{name} description would be truncated")
            self.assertTrue(tool.description, f"{name} has no description")

    def test_image_tools_are_unstructured_and_core_tools_always_load(self) -> None:
        tools = self.tools()
        for name in ("vm_screenshot", "vm_click", "vm_type", "vm_key", "vm_act"):
            self.assertIsNone(tools[name].output_schema, f"{name} returns images, so it must not declare an output schema")
        for name in ("vm_list", "agent_status", "vm_screenshot", "vm_click", "vm_run"):
            self.assertTrue((tools[name].meta or {}).get("anthropic/alwaysLoad"), f"{name} should load up front")

    def test_instructions_point_agents_at_the_loop(self) -> None:
        from parallels_mcp.server import INSTRUCTIONS

        for phrase in ("agent_status", "vm_run", "vm_screenshot", "snapshot"):
            self.assertIn(phrase, INSTRUCTIONS)

    def test_instructions_say_when_to_reach_for_a_vm(self) -> None:
        from parallels_mcp.server import INSTRUCTIONS

        for phrase in ("isolated", "untrusted code", "vm_create", "generate_password=true", "vm_finish_install", "vm_run_ephemeral"):
            self.assertIn(phrase, INSTRUCTIONS)

    def test_creating_a_vm_loads_up_front(self) -> None:
        tools = self.tools()
        for name in ("vm_create", "vm_finish_install", "vm_run_ephemeral"):
            self.assertTrue((tools[name].meta or {}).get("anthropic/alwaysLoad"), f"{name} should load up front")
        self.assertIn("isolated", tools["vm_create"].description)

    def test_registers_changelog_resource(self) -> None:
        from parallels_mcp.server import get_changelog, vm_changelog

        self.assertIn("# Changelog", get_changelog())
        self.assertIn("# Changelog", asyncio.run(vm_changelog(latest_only=False)))

    def test_confirmation_guards_run_before_any_vm_lookup(self) -> None:
        for name, args in (
            ("snapshot_revert", {"vm": "test-vm", "confirm": False}),
        ):
            with self.assertRaises(ToolError) as caught:
                asyncio.run(mcp.call_tool(name, args))
            self.assertIn("confirm=true", str(caught.exception), name)
        for name, args in (
            ("vm_delete", {"vm": "test-vm", "confirm": False}),
            ("snapshot_delete", {"vm": "test-vm", "snapshot": "snap1", "confirm": False}),
        ):
            with self.assertRaises(ToolError) as caught:
                asyncio.run(mcp.call_tool(name, args))
            self.assertIn("manage all VMs", str(caught.exception), name)
            self.assertNotIn("confirm=true", str(caught.exception), name)
        with self.assertRaises(ToolError) as caught:
            asyncio.run(mcp.call_tool("snapshot_delete", {"vm": "test-vm", "snapshot": "snap1", "confirm": False}))
        self.assertIn("manage all VMs", str(caught.exception))
        self.assertNotIn("confirm=true", str(caught.exception))


class AnticipatedErrorReportingTests(unittest.TestCase):
    """The explanations in anticipated failures must reach the agent.

    MCP SDK 2.3+ hides the text of every exception but ToolError, so the server re-raises
    its own errors as ToolError; bugs (TypeError, ...) are left to the SDK's crash handling.
    """

    def setUp(self) -> None:
        from unittest import mock

        from parallels_mcp import server

        self.server = server
        self.mock = mock

    def call(self, name: str, args: dict) -> str:
        with self.assertRaises(ToolError) as caught:
            asyncio.run(mcp.call_tool(name, args))
        return str(caught.exception)

    def test_a_permission_refusal_keeps_its_explanation(self) -> None:
        from parallels_mcp.policy import AgentControlError

        refusal = AgentControlError("Agent control is turned off for 'Dev'. Ask the user to allow it.")
        with self.mock.patch.object(self.server.S.gate, "target", side_effect=refusal):
            message = self.call("vm_screenshot", {"vm": "Dev"})
        self.assertIn("Agent control is turned off for 'Dev'", message)

    def test_runtime_and_value_errors_keep_their_text(self) -> None:
        for error in (RuntimeError("The VM is not running; start it with vm_start."), ValueError("move needs x and y")):
            with self.subTest(error=type(error).__name__):
                with self.mock.patch.object(self.server.S.gate, "target", side_effect=error):
                    self.assertIn(str(error), self.call("vm_mouse", {"action": "move"}))

    def test_the_decorated_functions_still_raise_the_original_errors_when_called_directly(self) -> None:
        from parallels_mcp.policy import AgentControlError

        with self.mock.patch.object(self.server.S.gate, "target", side_effect=AgentControlError("nope")):
            with self.assertRaises(AgentControlError):
                asyncio.run(self.server.vm_screenshot(object(), vm="Dev"))


class LocateForClickTests(unittest.TestCase):
    def test_a_miss_waits_for_the_screen_to_settle_and_looks_once_more(self) -> None:
        from unittest import mock

        from parallels_mcp import server

        grid = object()
        answers = [(grid, []), (grid, [{"text": "Save", "center": [960, 148]}])]
        ocr = mock.AsyncMock(side_effect=answers)
        settle = mock.AsyncMock(return_value=True)
        with mock.patch.object(server, "_ocr", ocr), mock.patch.object(server.S.computer, "wait_until_settled", settle):
            target = server.Target(uuid="u", name="Dev", scope=None, client=None)  # type: ignore[arg-type]
            found_in, matches = asyncio.run(server._locate_for_click(target, "Save"))
        self.assertIs(found_in, grid)
        self.assertEqual([m["text"] for m in matches], ["Save"])
        self.assertEqual(ocr.await_count, 2)
        settle.assert_awaited_once()

    def test_an_empty_screen_read_is_tried_once_more(self) -> None:
        from unittest import mock

        from parallels_mcp import server
        from parallels_mcp.computer import Geometry, Shot
        from parallels_mcp.ocr import TextBox

        geometry = Geometry.fit(800, 600, 800, 600)
        shot = Shot(b"png", "image/png", geometry, None, (800, 600), 0.0)
        box = TextBox("Hello", 0.9, 10, 20, 40, 16)
        recognizer = mock.AsyncMock(side_effect=[[], [box]])
        settle = mock.AsyncMock(return_value=True)
        target = server.Target(uuid="u", name="Dev", scope=None, client=None)  # type: ignore[arg-type]
        with (
            mock.patch.object(server, "_geometry", mock.AsyncMock(return_value=geometry)),
            mock.patch.object(server.S.computer, "wait_for_complete_frame", mock.AsyncMock(return_value=0.0)),
            mock.patch.object(server.S.computer, "steady_screenshot", mock.AsyncMock(return_value=shot)),
            mock.patch.object(server.S.computer, "wait_until_settled", settle),
        ):
            _grid, lines = asyncio.run(server._ocr(target, None, recognizer))
        self.assertEqual([line["text"] for line in lines], ["Hello"])
        self.assertEqual(recognizer.await_count, 2)
        settle.assert_awaited_once()

    def test_text_found_on_the_first_read_is_not_read_again(self) -> None:
        from unittest import mock

        from parallels_mcp import server
        from parallels_mcp.computer import Geometry, Shot
        from parallels_mcp.ocr import TextBox

        geometry = Geometry.fit(800, 600, 800, 600)
        shot = Shot(b"png", "image/png", geometry, None, (800, 600), 0.0)
        recognizer = mock.AsyncMock(return_value=[TextBox("OK", 1.0, 1, 1, 10, 10)])
        settle = mock.AsyncMock()
        target = server.Target(uuid="u", name="Dev", scope=None, client=None)  # type: ignore[arg-type]
        with (
            mock.patch.object(server, "_geometry", mock.AsyncMock(return_value=geometry)),
            mock.patch.object(server.S.computer, "wait_for_complete_frame", mock.AsyncMock(return_value=0.0)),
            mock.patch.object(server.S.computer, "steady_screenshot", mock.AsyncMock(return_value=shot)),
            mock.patch.object(server.S.computer, "wait_until_settled", settle),
        ):
            asyncio.run(server._ocr(target, None, recognizer))
        self.assertEqual(recognizer.await_count, 1)
        settle.assert_not_awaited()

    def test_ocr_counts_one_capture_and_a_rate_error_stops_before_the_screen_is_read(self) -> None:
        from unittest import mock

        from parallels_mcp import server
        from parallels_mcp.computer import CaptureRateError, Geometry, Shot
        from parallels_mcp.ocr import TextBox

        geometry = Geometry.fit(800, 600, 800, 600)
        shot = Shot(b"png", "image/png", geometry, None, (800, 600), 0.0)
        note = mock.Mock()
        steady = mock.AsyncMock(return_value=shot)
        target = server.Target(uuid="u", name="Dev", scope=None, client=None)  # type: ignore[arg-type]
        recognizer = mock.AsyncMock(side_effect=[[], [TextBox("Hello", 0.9, 10, 20, 40, 16)]])
        with (
            mock.patch.object(server.S.computer, "note_capture", note),
            mock.patch.object(server, "_geometry", mock.AsyncMock(return_value=geometry)),
            mock.patch.object(server.S.computer, "wait_for_complete_frame", mock.AsyncMock(return_value=0.0)),
            mock.patch.object(server.S.computer, "wait_until_settled", mock.AsyncMock(return_value=True)),
            mock.patch.object(server.S.computer, "steady_screenshot", steady),
        ):
            asyncio.run(server._ocr(target, None, recognizer))
        note.assert_called_once_with("u")
        self.assertEqual(steady.await_count, 2)

        blocked = mock.Mock(side_effect=CaptureRateError("Too many screen captures for this VM (90 in the last minute)."))
        geometry_call = mock.AsyncMock(return_value=geometry)
        with (
            mock.patch.object(server.S.computer, "note_capture", blocked),
            mock.patch.object(server, "_geometry", geometry_call),
        ):
            with self.assertRaises(CaptureRateError):
                asyncio.run(server._ocr(target, None, mock.AsyncMock()))
        geometry_call.assert_not_awaited()

    def test_a_hit_is_used_at_once(self) -> None:
        from unittest import mock

        from parallels_mcp import server

        ocr = mock.AsyncMock(return_value=(object(), [{"text": "OK", "center": [1, 2]}]))
        settle = mock.AsyncMock()
        with mock.patch.object(server, "_ocr", ocr), mock.patch.object(server.S.computer, "wait_until_settled", settle):
            asyncio.run(server._locate_for_click(object(), "OK"))
        self.assertEqual(ocr.await_count, 1)
        settle.assert_not_awaited()


class RefusalLoggingTests(unittest.TestCase):
    def test_a_refusal_is_recorded_once_with_the_tools_name(self) -> None:
        from unittest import mock

        from parallels_mcp import server
        from parallels_mcp.policy import AgentControlError

        refusal = AgentControlError("Agent control is turned off for 'Dev'.")
        with mock.patch.object(server.S.gate, "target", side_effect=refusal), \
                mock.patch.object(server.S.gate, "record_denied") as record:
            with self.assertRaises(ToolError):
                asyncio.run(mcp.call_tool("vm_screenshot", {"vm": "Dev"}))
        record.assert_called_once()
        _, vm, action, error = record.call_args.args
        self.assertEqual((vm, action, error), ("Dev", "vm_screenshot", refusal))

    def test_a_refusal_already_in_the_log_is_not_recorded_again(self) -> None:
        from unittest import mock

        from parallels_mcp import server
        from parallels_mcp.policy import AgentControlError

        refusal = AgentControlError("already audited")
        refusal._pmcp_logged = True  # type: ignore[attr-defined]
        with mock.patch.object(server.S.gate, "target", side_effect=refusal), \
                mock.patch.object(server.S.gate, "record_denied") as record:
            with self.assertRaises(ToolError):
                asyncio.run(mcp.call_tool("vm_screenshot", {"vm": "Dev"}))
        record.assert_not_called()


class PortForwardRemoveTests(unittest.TestCase):
    def run_remove(self, rules: list, name: str) -> tuple[Any, Any]:
        from unittest import mock

        from parallels_mcp import server
        from parallels_mcp.gate import Target
        from parallels_mcp.policy import MAC

        target = Target(uuid="aaaa", name="Dev", scope=MAC, client=None)
        remove = mock.AsyncMock(return_value=f"Removed port forward {name}")
        with mock.patch.object(server.S.gate, "target", mock.AsyncMock(return_value=target)), \
                mock.patch.object(server, "list_port_forwards", mock.AsyncMock(return_value=rules)), \
                mock.patch.object(server, "remove_port_forward", remove):
            try:
                return asyncio.run(server.vm_port_forward(object(), consent=None, action="remove", vm="Dev", name=name)), remove
            except ValueError as exc:
                return exc, remove

    def test_a_rule_that_forwards_to_another_vm_is_never_removed(self) -> None:
        from parallels_mcp.manage import PortForward

        rules = [PortForward(name="web", protocol="tcp", host_port=8080, vm_port=80, destination="bbbb")]
        result, remove = self.run_remove(rules, "web")
        self.assertIsInstance(result, ValueError)
        self.assertIn("has no tcp port forward named 'web'", str(result))
        remove.assert_not_awaited()

    def test_the_vms_own_rule_is_removed(self) -> None:
        from parallels_mcp.manage import PortForward

        rules = [PortForward(name="web", protocol="tcp", host_port=8080, vm_port=80, destination="aaaa")]
        result, remove = self.run_remove(rules, "web")
        self.assertEqual(result, "Removed port forward web")
        remove.assert_awaited_once_with("web", protocol="tcp")


class WaitForWindowToolTests(unittest.IsolatedAsyncioTestCase):
    async def test_until_window_uses_exec_and_returns_the_window_list(self) -> None:
        import contextlib
        from types import SimpleNamespace
        from unittest import mock

        from parallels_mcp import server
        from parallels_mcp.desktop import WMCTRL_INSTALL, DesktopError
        from parallels_mcp.gate import Target
        from parallels_mcp.policy import MAC

        target = Target(uuid="u", name="Ubuntu", scope=MAC, client="test")
        seen: dict[str, Any] = {}

        async def fake_target(ctx: Any, vm: Any, capability: str, **kwargs: Any) -> Target:
            seen["capability"] = capability
            seen["read_only"] = kwargs.get("read_only")
            seen["calls"] = seen.get("calls", 0) + 1
            return target

        async def fake_require(resolved: Target, capability: str) -> None:
            seen.setdefault("require", []).append(capability)

        @contextlib.asynccontextmanager
        async def fake_audit(*_args: Any, **_kwargs: Any):
            yield

        async def fake_reply(resolved: Target, text: str, **kwargs: Any) -> str:
            seen["text"] = text
            seen["data"] = kwargs.get("data")
            return text

        async def fake_wait(_guest: Any, uuid: str, query: str, **kwargs: Any) -> dict[str, Any]:
            seen["uuid"] = uuid
            seen["query"] = query
            return {
                "action": "list",
                "os_family": "linux",
                "windows": [{"app": "Terminal", "title": "bash", "focused": True, "id": "0x2", "class": None}],
                "note": None,
                "matched": True,
            }

        @contextlib.asynccontextmanager
        async def quiet(*_args: Any, **_kwargs: Any):
            yield

        gate = SimpleNamespace(target=fake_target, require=fake_require, audit=fake_audit, reply=fake_reply)
        with mock.patch.object(server, "S", SimpleNamespace(gate=gate, guest=object())), \
                mock.patch.object(server, "wait_for_window", fake_wait), \
                mock.patch.object(server, "heartbeat", quiet):
            await server.vm_wait(object(), until_window=" Terminal ", screenshot=False)
        self.assertEqual(seen["capability"], "exec")
        self.assertTrue(seen["read_only"])
        self.assertNotIn("require", seen)
        self.assertEqual(seen["query"], "Terminal")
        self.assertIs(seen["data"]["met"], True)
        self.assertEqual(seen["text"], "Window 'Terminal' is open.")
        self.assertEqual(seen["data"]["windows"][0]["app"], "Terminal")
        self.assertNotIn("matched", seen["data"])

        async def missing(_guest: Any, uuid: str, query: str, **kwargs: Any) -> dict[str, Any]:
            raise DesktopError(WMCTRL_INSTALL)

        with mock.patch.object(server, "S", SimpleNamespace(gate=gate, guest=object())), \
                mock.patch.object(server, "wait_for_window", missing), \
                mock.patch.object(server, "heartbeat", quiet):
            with self.assertRaises(DesktopError) as caught:
                await server.vm_wait(object(), until_window="Terminal", screenshot=True)
        self.assertEqual(str(caught.exception), WMCTRL_INSTALL)
        self.assertEqual(seen["require"], ["screen"])

        calls = seen["calls"]
        with mock.patch.object(server, "S", SimpleNamespace(gate=gate, guest=object())), \
                mock.patch.object(server, "heartbeat", quiet):
            with self.assertRaises(ValueError) as caught:
                await server.vm_wait(object(), until_window="  ")
        self.assertIn("until_window", str(caught.exception))
        self.assertEqual(seen["calls"], calls)

    async def test_a_wait_longer_than_the_foreground_limit_is_still_waiting(self) -> None:
        import contextlib
        from types import SimpleNamespace
        from unittest import mock

        from parallels_mcp import server
        from parallels_mcp.gate import Target
        from parallels_mcp.policy import MAC

        target = Target(uuid="u", name="Ubuntu", scope=MAC, client="test")
        seen: dict[str, Any] = {}

        async def fake_target(*_args: Any, **_kwargs: Any) -> Target:
            return target

        @contextlib.asynccontextmanager
        async def fake_audit(*_args: Any, **_kwargs: Any):
            yield

        async def fake_reply(_target: Target, text: str, **kwargs: Any) -> str:
            seen["text"] = text
            seen["data"] = kwargs.get("data")
            return text

        slept: list[float] = []

        async def fake_sleep(seconds: float) -> None:
            slept.append(seconds)

        gate = SimpleNamespace(target=fake_target, audit=fake_audit, reply=fake_reply)
        with mock.patch.object(server, "S", SimpleNamespace(gate=gate)), mock.patch.object(server.asyncio, "sleep", fake_sleep):
            await server.vm_wait(object(), seconds=80, screenshot=False)
        self.assertEqual(slept, [50.0])
        self.assertFalse(seen["data"]["met"])
        self.assertTrue(seen["data"]["still_waiting"])
        self.assertEqual(seen["data"]["remaining_s"], 30.0)
        self.assertIn("Not met yet; call again", seen["text"])
        self.assertNotIn("about", seen["text"])


class UnknownArgumentTests(unittest.TestCase):
    def test_timeout_is_rejected_and_timeout_s_is_suggested(self) -> None:
        from mcp.server.mcpserver.exceptions import ToolError

        from parallels_mcp.server import mcp

        with self.assertRaises(ToolError) as caught:
            asyncio.run(mcp.call_tool("vm_wait_ready", {"vm": "Ubuntu", "timeout": 5}))
        message = str(caught.exception)
        self.assertIn("timeout", message)
        self.assertIn("timeout_s", message)
        self.assertIn("did you mean", message)
        self.assertNotIn("errors.pydantic.dev", message)

    def test_a_known_argument_is_not_rejected_as_unknown(self) -> None:
        from mcp.server.mcpserver.exceptions import ToolError

        from parallels_mcp.server import mcp

        with self.assertRaises(ToolError) as caught:
            asyncio.run(mcp.call_tool("vm_wait_ready", {"timeout_s": 1, "until_ip": False}))
        self.assertNotIn("Unknown argument", str(caught.exception))
