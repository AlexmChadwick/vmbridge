"""The command-line interface: the parser, the dispatcher and every subcommand, with services faked."""

import argparse
import atexit
import base64
import contextlib
import io
import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest import mock

_HOME = tempfile.mkdtemp(prefix="pmcp-test-cli-home-")
os.environ["PARALLELS_MCP_HOME"] = _HOME
os.environ["PARALLELS_MCP_NO_ELICIT"] = "1"
# Safety net: if anything here ever ran `security` by accident it would hit this missing file, not the login keychain.
os.environ.setdefault("PARALLELS_MCP_KEYCHAIN", os.path.join(_HOME, "never-created.keychain-db"))
atexit.register(shutil.rmtree, _HOME, ignore_errors=True)

from mcp_types import ImageContent, TextContent  # noqa: E402

from parallels_mcp import __version__, cli  # noqa: E402
from parallels_mcp.audit import ActivityLog  # noqa: E402
from parallels_mcp.cli import _local_time, _onoff, build_parser, status_data  # noqa: E402
from parallels_mcp.computer import Geometry, Shot  # noqa: E402
from parallels_mcp.guest import GuestExecResult  # noqa: E402
from parallels_mcp.paths import daemon_info_path  # noqa: E402
from parallels_mcp.policy import PolicyStore  # noqa: E402
from parallels_mcp.prl import CommandResult  # noqa: E402
from parallels_mcp.vm import VmService  # noqa: E402

UBUNTU = "11111111-1111-1111-1111-111111111111"
WINDOWS = "22222222-2222-2222-2222-222222222222"
PASSWORD = "hunter2-very-secret"

LIST_ROWS = [
    {"uuid": "{" + UBUNTU + "}", "name": "Ubuntu Dev", "status": "running"},
    {"uuid": "{" + WINDOWS + "}", "name": "Windows 11", "status": "stopped"},
]
INVENTORY_ROWS = [
    {"ID": "{" + UBUNTU + "}", "Name": "Ubuntu Dev", "State": "running", "OS": "ubuntu", "Type": "VM",
     "GuestTools": {"state": "installed", "version": "26.0"}, "Network": {"ipAddresses": [{"ip": "10.211.55.5"}]}},
    {"ID": "{" + WINDOWS + "}", "Name": "Windows 11", "State": "stopped", "OS": "win-11", "Type": "VM"},
]


# ------------------------------------------------------------------------------------------------ fakes


class FakeVmRunner:
    async def __call__(self, *args: str, timeout: float) -> Any:
        if args == ("list", "-a", "-j"):
            return LIST_ROWS
        if args == ("list", "-a", "-i", "-j"):
            return INVENTORY_ROWS
        raise AssertionError(args)


class FakeNative:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []
        self.closed = 0
        self.ping_error: Exception | None = None

    async def call(self, op: str, **kwargs: Any) -> Any:
        self.calls.append((op, kwargs))
        if op == "ping" and self.ping_error:
            raise self.ping_error
        return {"pid": 1}, b""

    async def close(self) -> None:
        self.closed += 1


def forbid_real_processes(testcase: unittest.TestCase) -> None:
    """Safety net: starting any real process (prlctl, prlsrvctl, osascript, security, ...) fails the test loudly."""

    def refuse(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError(f"a test started a real process: {args[:1]!r}")

    for target in ("subprocess.run", "subprocess.Popen", "asyncio.create_subprocess_exec", "asyncio.create_subprocess_shell", "os.system"):
        patcher = mock.patch(target, side_effect=refuse)
        patcher.start()
        testcase.addCleanup(patcher.stop)


class CliTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.home = Path(tempfile.mkdtemp(prefix="pmcp-test-cli-"))
        self.addCleanup(shutil.rmtree, self.home, ignore_errors=True)
        if hasattr(time, "tzset"):
            self.addCleanup(time.tzset)  # registered first, so it runs last: after the TZ override is undone
        env = mock.patch.dict(
            os.environ,
            {"PARALLELS_MCP_HOME": str(self.home / "state"), "PARALLELS_MCP_NO_ELICIT": "1", "TZ": "UTC",
             "PARALLELS_MCP_KEYCHAIN": str(self.home / "never-created.keychain-db")},
        )
        env.start()
        self.addCleanup(env.stop)
        if hasattr(time, "tzset"):
            time.tzset()
        env_without_debug = {k: v for k, v in os.environ.items() if k != "PARALLELS_MCP_DEBUG"}
        clean = mock.patch.dict(os.environ, env_without_debug, clear=True)
        clean.start()
        self.addCleanup(clean.stop)
        forbid_real_processes(self)
        self.native = FakeNative()
        self.guest = SimpleNamespace(run_shell=mock.AsyncMock(return_value=self.result()))
        self.computer = SimpleNamespace(screenshot=mock.AsyncMock(return_value=self.shot()))
        self.policy = PolicyStore()
        self.services = SimpleNamespace(
            vms=VmService(FakeVmRunner()), policy=self.policy, guest=self.guest, native=self.native, computer=self.computer
        )
        for patcher in (
            mock.patch("parallels_mcp.services.get_services", return_value=self.services),
            mock.patch("parallels_mcp.secrets.get_password", new=mock.AsyncMock(return_value=None)),
            mock.patch("parallels_mcp.secrets.set_password", new=mock.AsyncMock(return_value=None)),
            mock.patch("parallels_mcp.secrets.delete_password", new=mock.AsyncMock(return_value=True)),
            mock.patch("parallels_mcp.secrets.has_password", new=mock.AsyncMock(return_value=False)),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.secrets = sys.modules["parallels_mcp.secrets"]

    # -- helpers --------------------------------------------------------------------------------

    @staticmethod
    def result(stdout: str = "", stderr: str = "", returncode: int = 0) -> GuestExecResult:
        return GuestExecResult(vm="Ubuntu Dev", uuid=UBUNTU, command=["x"], returncode=returncode, ok=returncode == 0, stdout=stdout, stderr=stderr)

    @staticmethod
    def shot(data: bytes = b"\x89PNG-bytes") -> Shot:
        return Shot(data, "image/png", Geometry(2560, 1600, 1280, 800), None, (1280, 800), 0.0)

    def cli(self, *argv: str, stdin: str | None = None) -> tuple[Any, str, str]:
        """Run ``main(argv)`` and return (exit code, stdout, stderr). ``None`` means main returned normally."""

        out, err = io.StringIO(), io.StringIO()
        code: Any = None
        stack = contextlib.ExitStack()
        with stack:
            stack.enter_context(contextlib.redirect_stdout(out))
            stack.enter_context(contextlib.redirect_stderr(err))
            if stdin is not None:
                stack.enter_context(mock.patch("sys.stdin", io.StringIO(stdin)))
            try:
                cli.main(list(argv))
            except SystemExit as exc:
                code = exc.code
        return code, out.getvalue(), err.getvalue()

    def json_out(self, *argv: str, **kwargs: Any) -> Any:
        code, out, err = self.cli(*argv, **kwargs)
        self.assertEqual(code, 0, err)
        return json.loads(out)

    def events(self, **kwargs: Any) -> list[dict[str, Any]]:
        return ActivityLog().read(**kwargs)


# ================================================================================================
# The parser
# ================================================================================================


class ParserTests(unittest.TestCase):
    def parse(self, *argv: str) -> argparse.Namespace:
        return build_parser().parse_args(list(argv))

    def test_every_documented_subcommand_exists(self) -> None:
        parser = build_parser()
        subparsers = next(a for a in parser._actions if isinstance(a, argparse._SubParsersAction))
        self.assertEqual(
            set(subparsers.choices),
            {"serve", "status", "agent", "password", "log", "tool", "screenshot", "run", "doctor", "cleanup-orphans", "changelog", "daemon", "connect", "notes", "jobs"},
        )
        self.assertEqual(parser.prog, "vmbridge")

    def test_every_leaf_command_takes_json(self) -> None:
        for argv in (["serve"], ["status"], ["agent", "set", "VM"], ["agent", "manage-all", "on"], ["agent", "pause"], ["agent", "resume"],
                     ["agent", "list"], ["agent", "token", "VM"], ["password", "set", "VM"], ["password", "clear", "VM"], ["password", "status", "VM"],
                     ["log"], ["tool", "list"], ["screenshot", "VM"], ["run", "VM", "ls"], ["doctor"], ["cleanup-orphans"], ["changelog"], ["daemon", "run"],
                     ["daemon", "status"], ["daemon", "install"], ["daemon", "uninstall"], ["daemon", "stop"], ["connect"],
                     ["notes", "show", "VM"], ["notes", "clear", "VM"], ["jobs", "list"], ["jobs", "prune"]):
            with self.subTest(argv=argv):
                if argv[0] == "run":
                    namespace = self.parse("run", "--json", "VM", "ls")
                elif argv[0] == "tool":
                    namespace = self.parse("tool", "--json", "list")
                else:
                    namespace = self.parse(*argv[:-0 or None], "--json") if argv[0] not in {"agent", "password", "daemon"} else self.parse(*argv, "--json")
                self.assertIs(namespace.json, True)

    def test_defaults_are_off_or_empty(self) -> None:
        self.assertIs(self.parse("status").json, False)
        namespace = self.parse("agent", "set", "VM")
        self.assertEqual(
            (namespace.agent_action, namespace.vm, namespace.control, namespace.admin, namespace.inside_agent, namespace.inside_self_manage,
             namespace.auto_checkpoint, namespace.confirm_destructive, namespace.paused),
            ("set", "VM", None, None, None, None, None, None, None),
        )

    def test_agent_set_with_every_option(self) -> None:
        namespace = self.parse("agent", "set", "Ubuntu Dev", "--control", "off", "--admin", "on", "--inside-agent", "on", "--inside-self-manage", "off",
                               "--auto-checkpoint", "on", "--confirm-destructive", "on", "--paused", "off", "--json")
        self.assertEqual(
            (namespace.vm, namespace.control, namespace.admin, namespace.inside_agent, namespace.inside_self_manage, namespace.auto_checkpoint,
             namespace.confirm_destructive, namespace.paused, namespace.json),
            ("Ubuntu Dev", "off", "on", "on", "off", "on", "on", "off", True),
        )

    def test_the_other_agent_actions(self) -> None:
        self.assertEqual(self.parse("agent", "manage-all", "on").value, "on")
        for action in ("pause", "resume"):
            everyone, one = self.parse("agent", action), self.parse("agent", action, "Ubuntu")
            self.assertEqual((everyone.vm, everyone.all), (None, False))
            self.assertEqual((one.vm, one.all), ("Ubuntu", False))
            self.assertTrue(self.parse("agent", action, "--all").all)
        self.assertEqual(self.parse("agent", "list").agent_action, "list")
        token = self.parse("agent", "token", "Ubuntu", "--rotate")
        self.assertEqual((token.vm, token.rotate), ("Ubuntu", True))
        self.assertFalse(self.parse("agent", "token", "Ubuntu").rotate)

    def test_password_actions(self) -> None:
        namespace = self.parse("password", "set", "VM", "--user", "dev", "--stdin")
        self.assertEqual((namespace.password_action, namespace.vm, namespace.user, namespace.stdin), ("set", "VM", "dev", True))
        self.assertEqual(self.parse("password", "set", "VM").user, None)
        self.assertFalse(self.parse("password", "set", "VM").stdin)
        self.assertEqual(self.parse("password", "clear", "VM").password_action, "clear")
        self.assertEqual(self.parse("password", "status", "VM", "--json").json, True)

    def test_log_options(self) -> None:
        default = self.parse("log")
        self.assertEqual((default.vm, default.limit, default.follow), (None, 50, False))
        namespace = self.parse("log", "--vm", "Ubuntu", "--limit", "5", "-f")
        self.assertEqual((namespace.vm, namespace.limit, namespace.follow), ("Ubuntu", 5, True))
        self.assertTrue(self.parse("log", "--follow").follow)

    def test_tool_arguments(self) -> None:
        namespace = self.parse("tool", "vm_click", '{"x": 1}', "--save-images", "/tmp/out.png")
        self.assertEqual((namespace.name, namespace.arguments, namespace.save_images), ("vm_click", '{"x": 1}', "/tmp/out.png"))
        self.assertIsNone(self.parse("tool", "list").arguments)

    def test_screenshot_options(self) -> None:
        default = self.parse("screenshot", "VM")
        self.assertEqual((default.out, default.format, default.max_width, default.max_height), (None, "png", 1280, 800))
        namespace = self.parse("screenshot", "VM", "--out", "-", "--format", "jpeg", "--max-width", "640", "--max-height", "400")
        self.assertEqual((namespace.out, namespace.format, namespace.max_width, namespace.max_height), ("-", "jpeg", 640, 400))

    def test_run_collects_everything_after_the_vm_as_the_command(self) -> None:
        self.assertEqual(self.parse("run", "VM", "ls", "-la").cmd, ["ls", "-la"])
        self.assertEqual(self.parse("run", "VM").cmd, [])
        namespace = self.parse("run", "--admin", "--timeout", "5", "VM", "--", "ls")
        self.assertEqual((namespace.admin, namespace.timeout, namespace.cmd), (True, 5.0, ["ls"]))
        default = self.parse("run", "VM", "ls")
        self.assertEqual((default.admin, default.timeout), (False, 300.0))

    def test_doctor_daemon_connect_changelog(self) -> None:
        self.assertEqual(self.parse("doctor", "--vm", "X").vm, "X")
        self.assertIsNone(self.parse("doctor").vm)
        self.assertEqual(self.parse("changelog").command, "changelog")
        self.assertEqual(self.parse("daemon", "run", "--port", "9000").port, 9000)
        self.assertIsNone(self.parse("daemon", "run").port)
        for action in ("run", "status", "install", "uninstall", "stop"):
            self.assertEqual(self.parse("daemon", action).daemon_action, action)
        connect = self.parse("connect", "claude-code", "--inside", "Ubuntu", "--remove")
        self.assertEqual((connect.agent, connect.inside, connect.remove), ("claude-code", "Ubuntu", True))
        self.assertIsNone(self.parse("connect").agent)
        self.assertEqual(self.parse("connect", "list").agent, "list")

    def test_bad_command_lines_exit_with_status_2(self) -> None:
        for argv in (["agent"], ["password"], ["daemon"], ["bogus"], ["screenshot", "VM", "--format", "gif"], ["log", "--limit", "abc"],
                     ["daemon", "run", "--port", "abc"], ["screenshot"], ["agent", "set"], ["agent", "manage-all"], ["agent", "token"],
                     ["run", "--timeout", "soon", "VM"], ["status", "--nonsense"], ["notes"], ["jobs"]):
            with self.subTest(argv=argv):
                with contextlib.redirect_stderr(io.StringIO()):
                    with self.assertRaises(SystemExit) as caught:
                        build_parser().parse_args(argv)
                self.assertEqual(caught.exception.code, 2)

    def test_version_flag(self) -> None:
        for flag in ("--version", "-V"):
            with self.subTest(flag=flag):
                out = io.StringIO()
                with contextlib.redirect_stdout(out), self.assertRaises(SystemExit) as caught:
                    build_parser().parse_args([flag])
                self.assertEqual(caught.exception.code, 0)
                text = out.getvalue().strip()
                self.assertTrue(text == f"vmbridge {__version__}" or text.startswith(f"vmbridge {__version__} ("))

    def test_help_mentions_the_commands(self) -> None:
        text = build_parser().format_help()
        for name in ("agent", "password", "daemon", "connect", "run", "tool", "notes", "jobs"):
            self.assertIn(name, text)


class OnOffTests(unittest.TestCase):
    def test_truthy_and_falsy_words(self) -> None:
        for word in ("on", "ON", "true", "True", "yes", "1", "enable", "enabled", "Enabled"):
            with self.subTest(word=word):
                self.assertIs(_onoff(word), True)
        for word in ("off", "OFF", "false", "No", "0", "disable", "disabled", "DISABLED"):
            with self.subTest(word=word):
                self.assertIs(_onoff(word), False)

    def test_none_means_not_given(self) -> None:
        self.assertIsNone(_onoff(None))

    def test_anything_else_is_an_error(self) -> None:
        for word in ("maybe", "", "2", "onn", " on", "yes please"):
            with self.subTest(word=word):
                with self.assertRaisesRegex(argparse.ArgumentTypeError, "expected on/off"):
                    _onoff(word)


class LocalTimeTests(unittest.TestCase):
    def with_tz(self, tz: str, ts: str) -> str:
        if not hasattr(time, "tzset"):
            self.skipTest("no tzset on this platform")
        with mock.patch.dict(os.environ, {"TZ": tz}):
            time.tzset()
            try:
                return _local_time(ts)
            finally:
                pass

    def tearDown(self) -> None:
        if hasattr(time, "tzset"):
            time.tzset()

    def test_utc_timestamps_are_shown_in_local_time(self) -> None:
        self.assertEqual(self.with_tz("UTC", "2026-10-11T10:00:00.123Z"), "2026-10-11 10:00:00")
        self.assertEqual(self.with_tz("America/New_York", "2026-10-11T10:00:00.123Z"), "2026-10-11 06:00:00")
        self.assertEqual(self.with_tz("Asia/Tokyo", "2026-10-11T23:30:00.000Z"), "2026-10-12 08:30:00")

    def test_unparsable_timestamps_fall_back_to_the_first_nineteen_characters(self) -> None:
        self.assertEqual(_local_time("garbage"), "garbage")
        self.assertEqual(_local_time("2026-13-45T99:00:00Z"), "2026-13-45 99:00:00")
        self.assertEqual(_local_time("2026-10-11T10:00:00.123456789012345Zjunk"), "2026-10-11 10:00:00")


# ================================================================================================
# main()
# ================================================================================================


class MainDispatchTests(CliTestCase):
    def test_no_arguments_runs_the_stdio_server(self) -> None:
        with mock.patch("parallels_mcp.server.run_stdio") as run_stdio:
            for argv in ([], ["serve"], ["serve", "--json"]):
                with self.subTest(argv=argv):
                    run_stdio.reset_mock()
                    code, out, err = self.cli(*argv)
                    self.assertIsNone(code, "serving returns instead of exiting")
                    run_stdio.assert_called_once_with()
                    self.assertEqual((out, err), ("", ""))

    def test_the_version_aliases(self) -> None:
        for alias in ("version", "-v", "--version", "-V"):
            with self.subTest(alias=alias):
                code, out, _ = self.cli(alias)
                self.assertEqual(code, 0)
                self.assertTrue(out.strip() == f"vmbridge {__version__}" or out.strip().startswith(f"vmbridge {__version__} ("))

    def test_the_old_spellings_still_work(self) -> None:
        code, out, _ = self.cli("--changelog")
        self.assertEqual(code, 0)
        self.assertIn("# Changelog", out)
        self.assertEqual(self.cli("changelog")[1], out)
        for alias in ("check", "--doctor"):
            with self.subTest(alias=alias):
                with mock.patch("parallels_mcp.doctor.run_doctor", new=mock.AsyncMock(return_value=0)) as doctor:
                    self.assertEqual(self.cli(alias)[0], 0)
                doctor.assert_awaited_once_with()

    def test_a_handlers_return_value_is_the_exit_code(self) -> None:
        for value in (0, 1, 2, 3, 42):
            with self.subTest(value=value):
                with mock.patch("parallels_mcp.cli.cmd_status", new=mock.AsyncMock(return_value=value)):
                    self.assertEqual(self.cli("status")[0], value)

    def test_errors_are_one_line_on_stderr_with_exit_status_1(self) -> None:
        with mock.patch("parallels_mcp.cli.cmd_status", new=mock.AsyncMock(side_effect=RuntimeError("prlctl is not installed"))):
            code, out, err = self.cli("status")
        self.assertEqual((code, out, err), (1, "", "error: prlctl is not installed\n"))

    def test_debug_mode_shows_the_traceback_instead(self) -> None:
        with mock.patch.dict(os.environ, {"PARALLELS_MCP_DEBUG": "1"}):
            with mock.patch("parallels_mcp.cli.cmd_status", new=mock.AsyncMock(side_effect=RuntimeError("boom"))):
                with self.assertRaisesRegex(RuntimeError, "boom"):
                    self.cli("status")

    def test_ctrl_c_exits_with_130(self) -> None:
        with mock.patch("parallels_mcp.cli.cmd_status", new=mock.AsyncMock(side_effect=KeyboardInterrupt)):
            self.assertEqual(self.cli("status")[0], 130)

    def test_an_unknown_vm_is_reported_as_an_error(self) -> None:
        code, out, err = self.cli("agent", "pause", "Nope")
        self.assertEqual((code, out), (1, ""))
        self.assertIn("error: No VM named or identified by 'Nope'", err)
        self.assertIn("Ubuntu Dev", err)

    def test_bad_arguments_exit_with_2_and_explain(self) -> None:
        code, out, err = self.cli("agent")
        self.assertEqual((code, out), (2, ""))
        self.assertIn("required", err)

    def test_help_exits_cleanly(self) -> None:
        code, out, _ = self.cli("--help")
        self.assertEqual(code, 0)
        self.assertIn("usage: vmbridge", out)


# ================================================================================================
# agent
# ================================================================================================


class AgentCommandTests(CliTestCase):
    def test_set_control_off_by_name(self) -> None:
        data = self.json_out("agent", "set", "Ubuntu Dev", "--control", "off")
        self.assertEqual(
            data,
            {"vm": "Ubuntu Dev", "uuid": UBUNTU, "agent_control": False, "paused": False, "admin_exec": True, "inside_agent": False,
             "inside_self_manage": False, "auto_checkpoint": False, "confirm_destructive": False, "manage_all_vms": False, "signin_user": None, "token": None},
        )
        entry = self.policy.load().vm(UBUNTU)
        self.assertEqual((entry.agent_control, entry.name), (False, "Ubuntu Dev"))

    def test_the_vm_may_be_given_by_uuid(self) -> None:
        for ident in (UBUNTU, "{" + UBUNTU.upper() + "}"):
            with self.subTest(ident=ident):
                self.assertEqual(self.json_out("agent", "set", ident, "--paused", "on")["vm"], "Ubuntu Dev")
        self.assertEqual(list(self.policy.load().vms), [UBUNTU])

    def test_several_options_at_once_and_each_spelling(self) -> None:
        self.cli("agent", "set", "Ubuntu Dev", "--control", "off", "--admin", "no", "--auto-checkpoint", "yes", "--inside-self-manage", "1",
                 "--paused", "true")
        entry = self.policy.load().vm(UBUNTU)
        self.assertEqual(
            (entry.agent_control, entry.admin_exec, entry.auto_checkpoint, entry.inside_self_manage, entry.paused), (False, False, True, True, True)
        )

    def test_the_inside_agent_switch_issues_a_token_but_only_reports_that_one_exists(self) -> None:
        code, out, err = self.cli("agent", "set", "Ubuntu Dev", "--inside-agent", "on")
        token = self.policy.load().vm(UBUNTU).token
        self.assertTrue(token)
        self.assertEqual(json.loads(out)["token"], "set")
        self.assertNotIn(token, out)

    def test_the_change_is_logged_as_the_user(self) -> None:
        self.cli("agent", "set", "Ubuntu Dev", "--control", "off", "--paused", "on")
        (entry,) = self.events()
        self.assertEqual((entry["source"], entry["action"], entry["ok"], entry["vm"], entry["vm_name"]), ("user", "policy", True, UBUNTU, "Ubuntu Dev"))
        self.assertEqual(entry["summary"], "Ubuntu Dev: agent_control=off, paused=on")

    def test_set_without_options_changes_nothing_and_exits_2(self) -> None:
        code, out, err = self.cli("agent", "set", "Ubuntu Dev")
        self.assertEqual((code, out), (2, ""))
        self.assertIn("Nothing to change", err)
        self.assertEqual(self.policy.load().vms, {})
        self.assertEqual(self.events(), [])

    def test_a_bad_on_off_value_is_an_error_and_changes_nothing(self) -> None:
        code, out, err = self.cli("agent", "set", "Ubuntu Dev", "--control", "maybe")
        self.assertEqual((code, out), (1, ""))
        self.assertIn("expected on/off, got 'maybe'", err)
        self.assertEqual(self.policy.load().vms, {})

    def test_manage_all(self) -> None:
        self.assertEqual(self.json_out("agent", "manage-all", "on"), {"manage_all_vms": True})
        self.assertTrue(self.policy.load().manage_all_vms)
        self.assertEqual(self.json_out("agent", "manage-all", "off"), {"manage_all_vms": False})
        self.assertFalse(self.policy.load().manage_all_vms)
        self.assertEqual([e["summary"] for e in self.events()], ["Manage all VMs on", "Manage all VMs off"])

    def test_manage_all_rejects_other_words(self) -> None:
        code, _, err = self.cli("agent", "manage-all", "sure")
        self.assertEqual(code, 1)
        self.assertIn("expected on/off", err)
        self.assertFalse(self.policy.load().manage_all_vms)

    def test_pause_and_resume_everyone(self) -> None:
        for argv in (("agent", "pause"), ("agent", "pause", "--all")):
            with self.subTest(argv=argv):
                self.policy.update(lambda p: setattr(p, "agents_paused", False))
                self.assertEqual(self.json_out(*argv), {"agents_paused": True})
                self.assertTrue(self.policy.load().agents_paused)
        self.assertEqual(self.json_out("agent", "resume"), {"agents_paused": False})
        self.assertFalse(self.policy.load().agents_paused)
        self.assertIn("Paused all agents", [e["summary"] for e in self.events()])
        self.assertIn("Resumed all agents", [e["summary"] for e in self.events()])

    def test_pausing_one_vm_leaves_the_others_and_the_global_switch(self) -> None:
        self.assertEqual(self.json_out("agent", "pause", "Windows 11"), {"vm": "Windows 11", "paused": True})
        policy = self.policy.load()
        self.assertTrue(policy.vm(WINDOWS).paused)
        self.assertFalse(policy.vm(UBUNTU).paused)
        self.assertFalse(policy.agents_paused)
        self.assertEqual(self.json_out("agent", "resume", "Windows 11"), {"vm": "Windows 11", "paused": False})
        self.assertFalse(self.policy.load().vm(WINDOWS).paused)
        (first, second) = self.events()
        self.assertEqual((first["summary"], first["vm"]), ("Paused agents on Windows 11", WINDOWS))
        self.assertEqual(second["summary"], "Resumed agents on Windows 11")

    def test_all_overrides_a_vm_name(self) -> None:
        self.cli("agent", "pause", "Windows 11", "--all")
        self.assertTrue(self.policy.load().agents_paused)
        self.assertFalse(self.policy.load().vm(WINDOWS).paused)

    def test_list_prints_the_policy_with_tokens_hidden(self) -> None:
        self.cli("agent", "set", "Ubuntu Dev", "--inside-agent", "on")
        token = self.policy.load().vm(UBUNTU).token
        code, out, _ = self.cli("agent", "list")
        data = json.loads(out)
        self.assertEqual(data["vms"][UBUNTU]["token"], "set")
        self.assertNotIn(token, out)
        self.assertIs(data["manage_all_vms"], False)

    def test_token_is_refused_while_the_inside_agent_is_off(self) -> None:
        code, out, err = self.cli("agent", "token", "Ubuntu Dev")
        self.assertEqual((code, out), (2, ""))
        self.assertIn("'Agent inside the VM' is off for Ubuntu Dev", err)
        self.assertIn("agent set 'Ubuntu Dev' --inside-agent on", err)

    def test_token_shows_the_bearer_header_and_urls(self) -> None:
        self.cli("agent", "set", "Ubuntu Dev", "--inside-agent", "on")
        token = self.policy.load().vm(UBUNTU).token
        with mock.patch("parallels_mcp.daemon.inside_urls", return_value=["http://10.211.55.2:7865/mcp"]):
            data = self.json_out("agent", "token", "Ubuntu Dev")
        self.assertEqual(data, {"vm": "Ubuntu Dev", "token": token, "urls": ["http://10.211.55.2:7865/mcp"], "header": f"Authorization: Bearer {token}"})

    def test_token_rotate_issues_a_new_secret(self) -> None:
        self.cli("agent", "set", "Ubuntu Dev", "--inside-agent", "on")
        old = self.policy.load().vm(UBUNTU).token
        with mock.patch("parallels_mcp.daemon.inside_urls", return_value=[]):
            data = self.json_out("agent", "token", "Ubuntu Dev", "--rotate")
        self.assertNotEqual(data["token"], old)
        self.assertEqual(self.policy.load().vm(UBUNTU).token, data["token"])
        self.assertIsNone(self.policy.vm_for_token(old))
        self.assertEqual(data["urls"], [])


# ================================================================================================
# password
# ================================================================================================


class PasswordCommandTests(CliTestCase):
    def test_status_without_a_stored_password(self) -> None:
        self.assertEqual(self.json_out("password", "status", "Ubuntu Dev"), {"vm": "Ubuntu Dev", "has_password": False, "user": None})

    def test_status_with_a_stored_password_names_the_user_only(self) -> None:
        self.secrets.get_password.return_value = ("dev", PASSWORD)
        code, out, err = self.cli("password", "status", "Ubuntu Dev")
        self.assertEqual(json.loads(out), {"vm": "Ubuntu Dev", "has_password": True, "user": "dev"})
        self.assertNotIn(PASSWORD, out + err)
        self.secrets.get_password.assert_awaited_once_with(UBUNTU)

    def test_set_reads_the_password_from_stdin(self) -> None:
        code, out, err = self.cli("password", "set", "Ubuntu Dev", "--user", "dev", "--stdin", stdin=PASSWORD + "\n")
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out), {"vm": "Ubuntu Dev", "user": "dev", "has_password": True})
        self.secrets.set_password.assert_awaited_once_with(UBUNTU, "dev", PASSWORD)
        self.assertEqual(self.policy.load().vm(UBUNTU).signin_user, "dev")
        self.assertEqual(self.policy.load().vm(UBUNTU).name, "Ubuntu Dev")

    def test_set_never_shows_or_logs_the_password(self) -> None:
        code, out, err = self.cli("password", "set", "Ubuntu Dev", "--user", "dev", "--stdin", stdin=PASSWORD + "\n")
        self.assertNotIn(PASSWORD, out + err)
        log_text = ActivityLog().path.read_text(encoding="utf-8")
        self.assertNotIn(PASSWORD, log_text)
        self.assertNotIn(PASSWORD, self.policy.path.read_text(encoding="utf-8"))
        (entry,) = self.events()
        self.assertEqual(entry["summary"], "Stored sign-in password for dev on Ubuntu Dev")
        self.assertEqual(entry["action"], "password")

    def test_only_the_final_newline_of_the_input_is_removed(self) -> None:
        self.cli("password", "set", "Ubuntu Dev", "--user", "dev", "--stdin", stdin="  pass with spaces  \n")
        self.assertEqual(self.secrets.set_password.await_args.args[2], "  pass with spaces  ")

    def test_set_prompts_for_the_missing_user_and_the_password(self) -> None:
        with mock.patch("builtins.input", return_value="  dev  ") as ask, mock.patch("getpass.getpass", return_value=PASSWORD) as getpass:
            code, out, err = self.cli("password", "set", "Ubuntu Dev")
        self.assertEqual(code, 0, err)
        self.assertIn("Ubuntu Dev", ask.call_args.args[0])
        self.assertIn("dev", getpass.call_args.args[0])
        self.assertIn("Ubuntu Dev", getpass.call_args.args[0])
        self.secrets.set_password.assert_awaited_once_with(UBUNTU, "dev", PASSWORD)

    def test_a_keychain_failure_is_an_error_and_leaves_the_policy_alone(self) -> None:
        self.secrets.set_password.side_effect = self.secrets.KeychainError("Could not save the password to the Keychain: locked")
        code, out, err = self.cli("password", "set", "Ubuntu Dev", "--user", "dev", "--stdin", stdin=PASSWORD + "\n")
        self.assertEqual((code, out), (1, ""))
        self.assertIn("Keychain", err)
        self.assertNotIn(PASSWORD, err)
        self.assertIsNone(self.policy.load().vm(UBUNTU).signin_user)

    def test_clear(self) -> None:
        self.policy.update_vm(UBUNTU, signin_user="dev")
        self.assertEqual(self.json_out("password", "clear", "Ubuntu Dev"), {"vm": "Ubuntu Dev", "deleted": True, "has_password": False})
        self.secrets.delete_password.assert_awaited_once_with(UBUNTU)
        self.assertIsNone(self.policy.load().vm(UBUNTU).signin_user)

    def test_clear_reports_when_nothing_was_stored(self) -> None:
        self.secrets.delete_password.return_value = False
        self.assertEqual(self.json_out("password", "clear", "Ubuntu Dev")["deleted"], False)


# ================================================================================================
# log
# ================================================================================================


class LogCommandTests(CliTestCase):
    def put(self, *events: dict[str, Any]) -> None:
        path = ActivityLog().path
        path.write_text("".join(json.dumps(e) + "\n" for e in events), encoding="utf-8")

    @staticmethod
    def entry(ts: str, summary: str, *, ok: bool = True, vm: str | None = UBUNTU, name: str | None = "Ubuntu Dev", client: str | None = "claude-code",
              source: str = "mac", action: str = "vm_click", error: str | None = None) -> dict[str, Any]:
        event: dict[str, Any] = {"ts": ts, "session": "s", "pid": 1, "source": source, "client": client, "vm": vm, "vm_name": name,
                                 "action": action, "summary": summary, "ok": ok}
        if error:
            event["error"] = error
        return event

    def test_the_human_format_has_time_mark_vm_client_action_and_summary(self) -> None:
        self.put(self.entry("2026-10-11T10:00:00.250Z", "click (10, 20)"))
        code, out, _ = self.cli("log")
        self.assertEqual(code, 0)
        self.assertEqual(out, f"2026-10-11 10:00:00  ✓ {'Ubuntu Dev':<20} {'claude-code':<14} {'vm_click':<18} click (10, 20)\n")

    def test_failures_get_a_cross_and_their_error(self) -> None:
        self.put(self.entry("2026-10-11T10:00:00.000Z", "run ls", ok=False, error="The VM is not running"))
        _, out, _ = self.cli("log")
        self.assertIn("✗", out)
        self.assertTrue(out.rstrip().endswith("run ls  — The VM is not running"))

    def test_long_errors_are_cut_and_long_names_truncated(self) -> None:
        self.put(self.entry("2026-10-11T10:00:00.000Z", "x", ok=False, name="A very long virtual machine name", error="e" * 500))
        _, out, _ = self.cli("log")
        self.assertIn("A very long virtual ", out)
        self.assertNotIn("A very long virtual m", out)
        self.assertEqual(out.rstrip().split("— ")[1], "e" * 200)

    def test_events_without_a_vm_or_client_still_print(self) -> None:
        self.put(self.entry("2026-10-11T10:00:00.000Z", "Settings: x=1", vm=None, name=None, client=None, source="user", action="app"))
        _, out, _ = self.cli("log")
        self.assertIn(f"{'-':<20} {'user':<14} {'app':<18} Settings: x=1", out)

    def test_events_print_oldest_first(self) -> None:
        self.put(*(self.entry(f"2026-10-11T10:00:0{i}.000Z", f"event {i}") for i in range(3)))
        _, out, _ = self.cli("log")
        self.assertEqual([line.split()[-2:] for line in out.splitlines()], [["event", "0"], ["event", "1"], ["event", "2"]])

    def test_limit_and_vm_filters(self) -> None:
        self.put(*(self.entry(f"2026-10-11T10:00:0{i}.000Z", f"event {i}", vm=UBUNTU if i % 2 == 0 else WINDOWS, name="Ubuntu Dev" if i % 2 == 0 else "Windows 11")
                   for i in range(6)))
        _, out, _ = self.cli("log", "--limit", "2")
        self.assertEqual(len(out.splitlines()), 2)
        self.assertTrue(out.splitlines()[-1].endswith("event 5"))
        _, out, _ = self.cli("log", "--vm", "Windows 11")
        self.assertEqual(len(out.splitlines()), 3)
        _, out, _ = self.cli("log", "--vm", UBUNTU)
        self.assertEqual(len(out.splitlines()), 3)

    def test_json_prints_the_raw_events_as_a_list(self) -> None:
        self.put(self.entry("2026-10-11T10:00:00.000Z", "a"), self.entry("2026-10-11T10:00:01.000Z", "b"))
        data = self.json_out("log", "--json")
        self.assertEqual([e["summary"] for e in data], ["a", "b"])
        self.assertEqual(data[0]["vm"], UBUNTU)

    def test_an_empty_log(self) -> None:
        self.assertEqual(self.cli("log"), (0, "", ""))
        self.assertEqual(self.json_out("log", "--json"), [])

    def test_follow_prints_new_events_until_interrupted(self) -> None:
        self.put(self.entry("2026-10-11T10:00:00.000Z", "old"))
        ticks = {"n": 0}

        async def fake_sleep(delay: float) -> None:
            ticks["n"] += 1
            if ticks["n"] == 1:
                with open(ActivityLog().path, "a", encoding="utf-8") as handle:
                    handle.write(json.dumps(self.entry("2026-10-11T10:00:05.000Z", "new one")) + "\n")
            elif ticks["n"] >= 3:
                raise KeyboardInterrupt

        with mock.patch("parallels_mcp.cli.asyncio.sleep", new=fake_sleep):
            code, out, _ = self.cli("log", "-f")
        self.assertEqual(code, 0)
        lines = out.splitlines()
        self.assertEqual(len(lines), 2, "each event is shown exactly once")
        self.assertTrue(lines[0].endswith("old"))
        self.assertTrue(lines[1].endswith("new one"))

    def test_follow_with_json_prints_one_event_per_line(self) -> None:
        self.put(self.entry("2026-10-11T10:00:00.000Z", "old"))
        calls = {"n": 0}

        async def fake_sleep(delay: float) -> None:
            calls["n"] += 1
            if calls["n"] > 1:
                raise KeyboardInterrupt

        with mock.patch("parallels_mcp.cli.asyncio.sleep", new=fake_sleep):
            code, out, _ = self.cli("log", "--json", "-f")
        self.assertEqual(code, 0)
        self.assertEqual([json.loads(line)["summary"] for line in out.splitlines()], ["old"])


# ================================================================================================
# tool
# ================================================================================================


class ToolCommandTests(CliTestCase):
    def call(self, result: Any = None, *argv: str, error: Exception | None = None) -> tuple[Any, str, str, mock.AsyncMock]:
        from parallels_mcp import server

        call_tool = mock.AsyncMock(return_value=result, side_effect=error)
        with mock.patch.object(server.mcp, "call_tool", new=call_tool):
            code, out, err = self.cli("tool", *argv)
        return code, out, err, call_tool

    @staticmethod
    def blocks(*content: Any, structured: Any = None, is_error: bool = False) -> SimpleNamespace:
        return SimpleNamespace(content=list(content), structured_content=structured, is_error=is_error)

    def test_tool_list_names_every_tool_with_a_one_line_description(self) -> None:
        tools = self.json_out("tool", "list")
        names = [t["name"] for t in tools]
        self.assertEqual(len(names), len(set(names)), "tool names are unique")
        self.assertGreaterEqual(len(names), 40)
        for expected in ("vm_list", "vm_status", "vm_click", "vm_type", "vm_key", "vm_run", "vm_screenshot", "agent_status", "snapshot_create", "vm_sign_in"):
            self.assertIn(expected, names)
        for tool in tools:
            with self.subTest(tool=tool["name"]):
                self.assertEqual(set(tool), {"name", "title", "description"})
                self.assertTrue(tool["description"])
                self.assertNotIn("\n", tool["description"])

    def test_tool_list_matches_the_server_registry(self) -> None:
        import asyncio

        from parallels_mcp.server import mcp

        registered = {t.name for t in asyncio.run(mcp.list_tools())}
        self.assertEqual({t["name"] for t in self.json_out("tool", "list")}, registered)

    def test_tool_list_needs_no_services(self) -> None:
        self.assertEqual(self.cli("tool", "list")[0], 0)
        self.assertEqual(self.native.closed, 0, "listing never starts (or closes) the SDK worker")

    def test_text_results_are_printed_line_by_line(self) -> None:
        result = self.blocks(TextContent(type="text", text="first"), TextContent(type="text", text="second\nline"))
        code, out, err, call_tool = self.call(result, "vm_status", '{"vm": "Ubuntu Dev"}')
        self.assertEqual((code, out, err), (0, "first\nsecond\nline\n", ""))
        call_tool.assert_awaited_once_with("vm_status", {"vm": "Ubuntu Dev"})

    def test_arguments_default_to_an_empty_object(self) -> None:
        _, _, _, call_tool = self.call(self.blocks(TextContent(type="text", text="x")), "vm_list")
        call_tool.assert_awaited_once_with("vm_list", {})

    def test_images_are_summarised_unless_saved(self) -> None:
        data = base64.b64encode(b"x" * 300).decode()
        result = self.blocks(TextContent(type="text", text="Clicked."), ImageContent(type="image", data=data, mime_type="image/png"))
        code, out, _, _ = self.call(result, "vm_click", '{"x": 1, "y": 2}')
        self.assertEqual(code, 0)
        self.assertEqual(out.splitlines(), ["Clicked.", "[image image/png, 300 bytes; pass --save-images PATH]"])

    def test_images_can_be_saved(self) -> None:
        target = self.home / "shots" / "screen.png"
        data = base64.b64encode(b"\x89PNG-real-bytes").decode()
        result = self.blocks(ImageContent(type="image", data=data, mime_type="image/png"))
        code, out, _, _ = self.call(result, "vm_screenshot", "{}", "--save-images", str(target))
        self.assertEqual(code, 0)
        self.assertEqual(target.read_bytes(), b"\x89PNG-real-bytes", "missing folders are created")
        self.assertEqual(out.strip(), f"[image saved to {target}]")

    def test_structured_results_are_printed_as_json_and_the_wrapper_is_removed(self) -> None:
        result = self.blocks(TextContent(type="text", text="ignored"), structured={"result": [{"name": "Ubuntu Dev"}]})
        code, out, _, _ = self.call(result, "vm_list")
        self.assertEqual(json.loads(out), [{"name": "Ubuntu Dev"}])

    def test_other_structured_results_are_printed_whole(self) -> None:
        result = self.blocks(TextContent(type="text", text="ignored"), structured={"state": "running", "vm": "x"})
        code, out, _, _ = self.call(result, "vm_status")
        self.assertEqual(json.loads(out), {"state": "running", "vm": "x"})

    def test_structured_results_still_mention_images(self) -> None:
        data = base64.b64encode(b"abcdef").decode()
        result = self.blocks(ImageContent(type="image", data=data, mime_type="image/jpeg"), structured={"ok": True})
        _, out, _, _ = self.call(result, "vm_click")
        self.assertIn('"ok": true', out)
        self.assertIn("[image image/jpeg, 6 bytes; pass --save-images PATH]", out)

    def test_tool_errors_exit_with_1(self) -> None:
        result = self.blocks(TextContent(type="text", text="The VM is not running"), is_error=True)
        code, out, _, _ = self.call(result, "vm_click", "{}")
        self.assertEqual(code, 1)
        self.assertIn("The VM is not running", out)

    def test_raised_tool_errors_lose_the_framework_prefix(self) -> None:
        from mcp.server.mcpserver.exceptions import ToolError

        code, out, err, _ = self.call(None, "vm_delete", '{"vm": "x"}', error=ToolError("Error executing tool vm_delete: confirm=true is required"))
        self.assertEqual((code, out), (1, ""))
        self.assertEqual(err, "error: confirm=true is required\n")

    def test_invalid_json_arguments_are_an_error(self) -> None:
        code, out, err, call_tool = self.call(None, "vm_click", "{not json")
        self.assertEqual((code, out), (1, ""))
        self.assertTrue(err.startswith("error: "))
        call_tool.assert_not_awaited()

    def test_the_sdk_worker_is_closed_after_a_call(self) -> None:
        self.call(self.blocks(TextContent(type="text", text="x")), "vm_list")
        self.assertEqual(self.native.closed, 1)

    def test_the_sdk_worker_is_closed_after_a_failed_call(self) -> None:
        from mcp.server.mcpserver.exceptions import ToolError

        self.call(None, "vm_list", "{}", error=ToolError("nope"))
        self.assertEqual(self.native.closed, 1)

    def test_a_missing_tool_name_is_a_usage_error(self) -> None:
        self.assertEqual(self.cli("tool")[0], 2)


# ================================================================================================
# screenshot
# ================================================================================================


class ScreenshotCommandTests(CliTestCase):
    def test_a_screenshot_is_saved_where_asked(self) -> None:
        target = self.home / "out.png"
        data = self.json_out("screenshot", "Ubuntu Dev", "--out", str(target))
        self.assertEqual(target.read_bytes(), b"\x89PNG-bytes")
        self.assertEqual(data, {"saved_to": str(target.resolve()), "screenshot_size": [1280, 800], "screen_size": [2560, 1600], "scale": 0.5})

    def test_the_request_is_forwarded_to_the_computer_service(self) -> None:
        self.cli("screenshot", "Ubuntu Dev", "--out", str(self.home / "a.png"), "--format", "jpeg", "--max-width", "640", "--max-height", "400")
        self.computer.screenshot.assert_awaited_once_with(UBUNTU, max_size=(640, 400), image_format="jpeg")

    def test_the_defaults_are_png_at_1280_by_800(self) -> None:
        self.cli("screenshot", "Ubuntu Dev", "--out", str(self.home / "a.png"))
        self.computer.screenshot.assert_awaited_once_with(UBUNTU, max_size=(1280, 800), image_format="png")

    def test_the_default_file_name_is_the_vm_name_with_the_right_extension(self) -> None:
        cwd = os.getcwd()
        os.chdir(self.home)
        self.addCleanup(os.chdir, cwd)
        self.cli("screenshot", "Ubuntu Dev")
        self.assertTrue((self.home / "Ubuntu Dev.png").is_file())
        self.computer.screenshot.return_value = Shot(b"\xff\xd8jpeg", "image/jpeg", Geometry(2560, 1600, 1280, 800), None, (1280, 800), 0.0)
        self.cli("screenshot", "Ubuntu Dev", "--format", "jpeg")
        self.assertTrue((self.home / "Ubuntu Dev.jpg").is_file())

    def test_the_file_name_follows_what_was_captured_not_what_was_asked(self) -> None:
        # Without the SDK the capture can come back as PNG; never put PNG bytes in a .jpg file.
        cwd = os.getcwd()
        os.chdir(self.home)
        self.addCleanup(os.chdir, cwd)
        self.cli("screenshot", "Ubuntu Dev", "--format", "jpeg")
        self.assertTrue((self.home / "Ubuntu Dev.png").is_file())
        self.assertFalse((self.home / "Ubuntu Dev.jpg").exists())

    def test_a_dash_writes_the_bytes_to_stdout(self) -> None:
        buffer = io.BytesIO()
        out = io.TextIOWrapper(buffer, encoding="utf-8")
        with mock.patch("sys.stdout", out):
            try:
                cli.main(["screenshot", "Ubuntu Dev", "--out", "-"])
            except SystemExit as exc:
                self.assertEqual(exc.code, 0)
        out.flush()
        self.assertEqual(buffer.getvalue(), b"\x89PNG-bytes")

    def test_the_sdk_worker_is_closed_even_when_the_capture_fails(self) -> None:
        self.computer.screenshot.side_effect = RuntimeError("The VM is not running")
        code, _, err = self.cli("screenshot", "Ubuntu Dev", "--out", str(self.home / "a.png"))
        self.assertEqual(code, 1)
        self.assertIn("The VM is not running", err)
        self.assertEqual(self.native.closed, 1)
        self.assertFalse((self.home / "a.png").exists())

    def test_an_unknown_vm_is_an_error(self) -> None:
        code, _, err = self.cli("screenshot", "Nope", "--out", str(self.home / "a.png"))
        self.assertEqual(code, 1)
        self.assertIn("No VM named", err)
        self.computer.screenshot.assert_not_awaited()

    def test_the_user_is_never_blocked_by_agent_policy(self) -> None:
        self.policy.update_vm(UBUNTU, agent_control=False, paused=True)
        self.policy.update(lambda p: setattr(p, "agents_paused", True))
        code, _, err = self.cli("screenshot", "Ubuntu Dev", "--out", str(self.home / "a.png"))
        self.assertEqual(code, 0, err)


# ================================================================================================
# run
# ================================================================================================


class RunCommandTests(CliTestCase):
    def run_cmd(self, *argv: str) -> tuple[Any, str, str]:
        return self.cli("run", *argv)

    def shell_call(self) -> tuple[str, dict[str, Any]]:
        call = self.guest.run_shell.await_args
        return call.args[1], call.kwargs

    def test_a_second_double_dash_belongs_to_the_command(self) -> None:
        code, _, err = self.run_cmd("Ubuntu Dev", "--", "git", "checkout", "--", "README.md")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.shell_call()[0], "git checkout -- README.md")
        code, _, err = self.cli("run", "--admin", "Ubuntu Dev", "--json", "--", "ls", "--", "-x")
        self.assertEqual(code, 0, err)
        command, kwargs = self.shell_call()
        self.assertEqual((command, kwargs["admin"]), ("ls -- -x", True))

    def test_a_command_after_double_dash(self) -> None:
        code, out, err = self.run_cmd("Ubuntu Dev", "--", "ls", "-la")
        self.assertEqual(code, 0, err)
        command, kwargs = self.shell_call()
        self.assertEqual(self.guest.run_shell.await_args.args[0], UBUNTU)
        self.assertEqual(command, "ls -la")
        self.assertEqual((kwargs["admin"], kwargs["timeout"]), (False, 300.0))

    def test_a_command_without_double_dash(self) -> None:
        self.run_cmd("Ubuntu Dev", "ls", "-la")
        self.assertEqual(self.shell_call()[0], "ls -la")

    def test_a_single_argument_is_a_shell_line_as_typed(self) -> None:
        self.run_cmd("Ubuntu Dev", "--", "echo hi | wc -c && ls *.txt")
        self.assertEqual(self.shell_call()[0], "echo hi | wc -c && ls *.txt")

    def test_several_arguments_are_an_argv_that_keeps_its_grouping(self) -> None:
        self.run_cmd("Ubuntu Dev", "--", "echo", "a b", "it's")
        self.assertEqual(self.shell_call()[0], "echo 'a b' 'it'\"'\"'s'")
        self.run_cmd("Ubuntu Dev", "--", "sh", "-c", "echo $HOME")
        self.assertEqual(self.shell_call()[0], "sh -c 'echo $HOME'")

    def test_plain_words_are_not_quoted(self) -> None:
        self.run_cmd("Ubuntu Dev", "--", "git", "status", "--short", "/tmp/a-b_c.d")
        self.assertEqual(self.shell_call()[0], "git status --short /tmp/a-b_c.d")

    def test_admin_before_the_vm_name(self) -> None:
        self.run_cmd("--admin", "Ubuntu Dev", "--", "id")
        self.assertIs(self.shell_call()[1]["admin"], True)

    def test_admin_after_the_vm_name_but_before_double_dash(self) -> None:
        self.run_cmd("Ubuntu Dev", "--admin", "--", "id")
        command, kwargs = self.shell_call()
        self.assertEqual((command, kwargs["admin"]), ("id", True))

    def test_timeout_in_either_position(self) -> None:
        self.run_cmd("--timeout", "9", "Ubuntu Dev", "--", "sleep", "1")
        self.assertEqual(self.shell_call()[1]["timeout"], 9.0)
        self.run_cmd("Ubuntu Dev", "--timeout", "5", "--", "sleep", "1")
        command, kwargs = self.shell_call()
        self.assertEqual((command, kwargs["timeout"]), ("sleep 1", 5.0))

    def test_both_options_after_the_vm_name(self) -> None:
        self.run_cmd("Ubuntu Dev", "--admin", "--timeout", "7", "--", "id")
        command, kwargs = self.shell_call()
        self.assertEqual((command, kwargs["admin"], kwargs["timeout"]), ("id", True, 7.0))

    def test_options_after_the_command_belong_to_the_command(self) -> None:
        self.run_cmd("Ubuntu Dev", "--", "echo", "--admin", "--timeout", "3")
        command, kwargs = self.shell_call()
        self.assertEqual((command, kwargs["admin"], kwargs["timeout"]), ("echo --admin --timeout 3", False, 300.0))

    def test_a_missing_command_prints_usage_and_exits_2(self) -> None:
        for argv in (("Ubuntu Dev",), ("Ubuntu Dev", "--"), ("Ubuntu Dev", "--", ""), ("Ubuntu Dev", "--admin", "--")):
            with self.subTest(argv=argv):
                code, out, err = self.run_cmd(*argv)
                self.assertEqual((code, out), (2, ""))
                self.assertIn("usage: vmbridge run VM [--admin] -- COMMAND", err)
        self.guest.run_shell.assert_not_awaited()

    def test_output_goes_to_the_matching_streams_and_the_exit_code_is_the_commands(self) -> None:
        self.guest.run_shell.return_value = self.result(stdout="listing", stderr="warning", returncode=3)
        code, out, err = self.run_cmd("Ubuntu Dev", "--", "ls")
        self.assertEqual((code, out, err), (3, "listing\n", "warning\n"))

    def test_silent_commands_print_nothing(self) -> None:
        self.assertEqual(self.run_cmd("Ubuntu Dev", "--", "true"), (0, "", ""))

    def test_json_dumps_the_whole_result(self) -> None:
        self.guest.run_shell.return_value = self.result(stdout="hi", returncode=0)
        code, out, _ = self.cli("run", "--json", "Ubuntu Dev", "--", "echo", "hi")
        data = json.loads(out)
        self.assertEqual((code, data["stdout"], data["returncode"], data["ok"]), (0, "hi", 0, True))

    def test_a_failing_command_still_exits_with_its_code_in_json_mode(self) -> None:
        self.guest.run_shell.return_value = self.result(stderr="boom", returncode=7)
        code, out, _ = self.cli("run", "--json", "Ubuntu Dev", "--", "false")
        self.assertEqual((code, json.loads(out)["returncode"]), (7, 7))

    def test_json_after_the_vm_name_is_honoured_too(self) -> None:
        # Fixed: options between the VM name and "--" are re-parsed by hand, and --json used to be silently dropped there.
        self.guest.run_shell.return_value = self.result(stdout="hi")
        code, out, _ = self.cli("run", "Ubuntu Dev", "--json", "--", "echo", "hi")
        self.assertEqual(json.loads(out)["stdout"], "hi")

    def test_every_option_may_sit_between_the_vm_name_and_double_dash(self) -> None:
        self.guest.run_shell.return_value = self.result(stdout="hi", returncode=4)
        code, out, _ = self.cli("run", "Ubuntu Dev", "--json", "--admin", "--timeout", "12", "--", "make", "test")
        self.assertEqual(code, 4)
        self.assertEqual(json.loads(out)["stdout"], "hi")
        command, kwargs = self.shell_call()
        self.assertEqual((command, kwargs["admin"], kwargs["timeout"]), ("make test", True, 12.0))

    def test_timeout_may_be_written_with_an_equals_sign(self) -> None:
        self.run_cmd("Ubuntu Dev", "--timeout=45", "--", "sleep", "1")
        command, kwargs = self.shell_call()
        self.assertEqual((command, kwargs["timeout"]), ("sleep 1", 45.0))

    def test_a_fractional_timeout_is_fine(self) -> None:
        self.run_cmd("Ubuntu Dev", "--timeout", "0.5", "--", "true")
        self.assertEqual(self.shell_call()[1]["timeout"], 0.5)

    def test_an_unknown_option_before_double_dash_is_a_usage_error_not_ignored(self) -> None:
        for option in ("--verbose", "-x", "--admn", "--json=1"):
            with self.subTest(option=option):
                self.guest.run_shell.reset_mock()
                code, out, err = self.run_cmd("Ubuntu Dev", option, "--", "ls")
                self.assertEqual((code, out), (2, ""))
                self.assertIn(f"unexpected '{option}' before '--'", err)
                self.assertIn("usage: vmbridge run VM [--admin] [--timeout S] [--json] -- COMMAND", err)
                self.guest.run_shell.assert_not_awaited()

    def test_a_stray_word_before_double_dash_is_a_usage_error(self) -> None:
        code, _, err = self.run_cmd("Ubuntu Dev", "ls", "--", "-la")
        self.assertEqual(code, 2)
        self.assertIn("unexpected 'ls' before '--'", err)
        self.guest.run_shell.assert_not_awaited()

    def test_a_timeout_without_a_usable_value_is_a_usage_error(self) -> None:
        for head in (["--timeout"], ["--timeout", "soon"], ["--timeout="], ["--timeout=soon"]):
            with self.subTest(head=head):
                self.guest.run_shell.reset_mock()
                code, out, err = self.run_cmd("Ubuntu Dev", *head, "--", "ls")
                self.assertEqual((code, out), (2, ""))
                self.assertIn("usage:", err)
                self.guest.run_shell.assert_not_awaited()

    def test_a_good_option_before_a_bad_one_does_not_run_anything(self) -> None:
        code, _, err = self.run_cmd("Ubuntu Dev", "--admin", "--bogus", "--", "id")
        self.assertEqual(code, 2)
        self.guest.run_shell.assert_not_awaited()

    def test_dashes_after_the_command_started_are_part_of_it(self) -> None:
        self.run_cmd("Ubuntu Dev", "--", "grep", "--json", "--bogus", "file")
        self.assertEqual(self.shell_call()[0], "grep --json --bogus file")
        self.assertIs(self.shell_call()[1]["admin"], False)

    def test_an_unknown_vm_is_an_error(self) -> None:
        code, _, err = self.run_cmd("Nope", "--", "ls")
        self.assertEqual(code, 1)
        self.assertIn("No VM named", err)
        self.guest.run_shell.assert_not_awaited()

    def test_a_guest_failure_is_an_error(self) -> None:
        self.guest.run_shell.side_effect = RuntimeError("Parallels Tools is not running")
        code, _, err = self.run_cmd("Ubuntu Dev", "--", "ls")
        self.assertEqual((code, err), (1, "error: Parallels Tools is not running\n"))


# ================================================================================================
# doctor, changelog, daemon, connect
# ================================================================================================


class DoctorCommandTests(CliTestCase):
    def report(self, ok: bool) -> SimpleNamespace:
        return SimpleNamespace(all_ok=ok, model_dump=lambda: {"all_ok": ok, "host_checks": [], "guest_checks": []})

    def test_plain_doctor_runs_the_interactive_report(self) -> None:
        with mock.patch("parallels_mcp.doctor.run_doctor", new=mock.AsyncMock(return_value=0)) as doctor:
            self.assertEqual(self.cli("doctor")[0], 0)
        doctor.assert_awaited_once_with()
        with mock.patch("parallels_mcp.doctor.run_doctor", new=mock.AsyncMock(return_value=1)):
            self.assertEqual(self.cli("doctor")[0], 1)

    def test_json_prints_the_report_and_exits_by_its_verdict(self) -> None:
        for ok, code in ((True, 0), (False, 1)):
            with self.subTest(ok=ok):
                doctor = mock.AsyncMock(return_value=self.report(ok))
                with mock.patch("parallels_mcp.doctor.run_doctor_report", new=doctor):
                    result, out, _ = self.cli("doctor", "--json")
                self.assertEqual((result, json.loads(out)["all_ok"]), (code, ok))
                doctor.assert_awaited_once_with(guest=self.guest, vm=None)

    def test_a_vm_report_checks_inside_that_vm(self) -> None:
        doctor = mock.AsyncMock(return_value=self.report(True))
        with mock.patch("parallels_mcp.doctor.run_doctor_report", new=doctor):
            code, out, _ = self.cli("doctor", "--vm", "Ubuntu Dev")
        self.assertEqual(code, 0)
        doctor.assert_awaited_once_with(guest=self.guest, vm="Ubuntu Dev")
        self.assertEqual(json.loads(out)["all_ok"], True)


class ChangelogCommandTests(CliTestCase):
    def test_the_changelog_is_printed(self) -> None:
        code, out, err = self.cli("changelog")
        self.assertEqual((code, err), (0, ""))
        self.assertIn("# Changelog", out)
        self.assertIn("## [", out)


class DaemonCommandTests(CliTestCase):
    def test_status_install_uninstall_and_stop_print_their_results(self) -> None:
        cases = {
            "status": ("daemon_status", {"running": False, "pid": None}),
            "install": ("install_launch_agent", {"ok": True, "plist": "/x.plist"}),
            "uninstall": ("uninstall_launch_agent", {"ok": True, "removed": False}),
            "stop": ("stop_daemon", {"ok": True, "stopped": None}),
        }
        for action, (function, result) in cases.items():
            with self.subTest(action=action):
                with mock.patch(f"parallels_mcp.daemon.{function}", return_value=result) as fake:
                    code, out, _ = self.cli("daemon", action)
                self.assertEqual((code, json.loads(out)), (0, result))
                fake.assert_called_once_with()

    def test_run_starts_the_server_on_the_given_port(self) -> None:
        with mock.patch("parallels_mcp.daemon.serve", new=mock.AsyncMock()) as serve:
            self.assertEqual(self.cli("daemon", "run", "--port", "9000")[0], 0)
            serve.assert_awaited_once_with(port=9000)
            serve.reset_mock()
            self.assertEqual(self.cli("daemon", "run")[0], 0)
            serve.assert_awaited_once_with(port=None)

    def test_a_refusal_to_start_is_reported(self) -> None:
        with mock.patch("parallels_mcp.daemon.serve", new=mock.AsyncMock(side_effect=SystemExit("The daemon is already running (pid 4242)."))):
            code, _, _ = self.cli("daemon", "run")
        self.assertEqual(code, "The daemon is already running (pid 4242).")


class ConnectCommandTests(CliTestCase):
    def test_listing(self) -> None:
        rows = [{"id": "codex", "detected": True}]
        for argv in (("connect",), ("connect", "list")):
            with self.subTest(argv=argv):
                with mock.patch("parallels_mcp.agents.list_host_agents", return_value=rows):
                    code, out, _ = self.cli(*argv)
                self.assertEqual((code, json.loads(out)), (0, rows))

    def test_connecting_and_removing_on_the_mac(self) -> None:
        connect = mock.AsyncMock(return_value={"ok": True, "message": "Added."})
        with mock.patch("parallels_mcp.agents.connect_host", new=connect):
            self.assertEqual(self.cli("connect", "claude-code")[0], 0)
            self.assertEqual(self.cli("connect", "claude-code", "--remove")[0], 0)
        self.assertEqual([(c.args, c.kwargs) for c in connect.await_args_list],
                         [(("claude-code",), {"remove": False}), (("claude-code",), {"remove": True})])

    def test_connecting_inside_a_vm(self) -> None:
        connect = mock.AsyncMock(return_value={"ok": True, "message": "Added inside."})
        with mock.patch("parallels_mcp.agents.connect_inside", new=connect):
            code, out, _ = self.cli("connect", "codex", "--inside", "Ubuntu Dev")
        self.assertEqual((code, json.loads(out)["message"]), (0, "Added inside."))
        connect.assert_awaited_once_with("codex", "Ubuntu Dev", remove=False)

    def test_failure_exits_with_1_and_prints_the_reason(self) -> None:
        with mock.patch("parallels_mcp.agents.connect_host", new=mock.AsyncMock(return_value={"ok": False, "message": "claude is not installed"})):
            code, out, _ = self.cli("connect", "claude-code")
        self.assertEqual((code, json.loads(out)["message"]), (1, "claude is not installed"))


# ================================================================================================
# status
# ================================================================================================


class StatusDataTests(CliTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.prlsrvctl = {
            ("prlsrvctl", "info", "-j"): CommandResult(("prlsrvctl",), 0, json.dumps({"Version": "26.0.1"}), ""),
        }

        async def run_argv(*args: str, timeout: float = 30.0, **kwargs: Any) -> CommandResult:
            outcome = self.prlsrvctl[args]
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        patcher = mock.patch("parallels_mcp.prl.run_argv", new=run_argv)
        patcher.start()
        self.addCleanup(patcher.stop)

    async def data(self, **kwargs: Any) -> dict[str, Any]:
        return await status_data(**kwargs)

    def run_status(self, **kwargs: Any) -> dict[str, Any]:
        import asyncio

        return asyncio.run(status_data(**kwargs))

    def test_the_document_has_the_documented_shape(self) -> None:
        data = self.run_status()
        self.assertEqual(set(data), {"version", "parallels", "policy", "vms"})
        self.assertTrue(data["version"] == __version__ or str(data["version"]).startswith(f"{__version__} ("))
        self.assertEqual(data["parallels"], {"sdk": True, "sdk_error": None, "version": "26.0.1"})
        self.assertNotIn("vms", data["policy"], "per-VM entries (and tokens) are not part of the policy summary")
        self.assertIs(data["policy"]["manage_all_vms"], False)

    def test_every_vm_has_its_state_os_ip_tools_and_agent_settings(self) -> None:
        ubuntu, windows = self.run_status()["vms"]
        self.assertEqual(
            {k: ubuntu[k] for k in ("uuid", "name", "state", "os", "os_family", "ip", "tools", "vm_type")},
            {"uuid": UBUNTU, "name": "Ubuntu Dev", "state": "running", "os": "ubuntu", "os_family": "linux", "ip": "10.211.55.5", "tools": "installed", "vm_type": "VM"},
        )
        self.assertEqual((windows["os_family"], windows["tools"], windows["ip"]), ("windows", "unknown", None))
        self.assertEqual(ubuntu["agent"]["agent_control"], True)
        self.assertIs(ubuntu["agent"]["has_password"], False)

    def test_agent_settings_reflect_the_policy_and_the_keychain(self) -> None:
        self.policy.update_vm(UBUNTU, agent_control=False, paused=True)
        self.secrets.has_password.side_effect = lambda uuid: uuid == WINDOWS
        ubuntu, windows = self.run_status()["vms"]
        self.assertEqual((ubuntu["agent"]["agent_control"], ubuntu["agent"]["paused"], ubuntu["agent"]["has_password"]), (False, True, False))
        self.assertIs(windows["agent"]["has_password"], True)

    def test_a_keychain_error_only_hides_the_password_flag(self) -> None:
        self.secrets.has_password.side_effect = RuntimeError("keychain locked")
        for vm in self.run_status()["vms"]:
            self.assertIs(vm["agent"]["has_password"], False)

    def test_the_last_activity_of_each_vm_is_attached(self) -> None:
        log = ActivityLog()
        log.record(source="mac", action="vm_click", summary="first", ok=True, vm_uuid=UBUNTU, vm_name="Ubuntu Dev")
        log.record(source="mac", action="vm_run", summary="second", ok=True, vm_uuid=UBUNTU, vm_name="Ubuntu Dev")
        log.record(source="user", action="policy", summary="no vm", ok=True)
        ubuntu, windows = self.run_status()["vms"]
        self.assertEqual(ubuntu["last_activity"]["summary"], "second")
        self.assertIsNone(windows["last_activity"])

    def test_an_unavailable_sdk_is_reported_not_fatal(self) -> None:
        self.native.ping_error = RuntimeError("The Parallels SDK is not installed")
        data = self.run_status()
        self.assertEqual((data["parallels"]["sdk"], data["parallels"]["sdk_error"]), (False, "The Parallels SDK is not installed"))
        self.assertEqual(len(data["vms"]), 2)

    def test_the_sdk_is_pinged_with_a_timeout(self) -> None:
        self.run_status()
        self.assertEqual(self.native.calls, [("ping", {"timeout": 15})])

    def test_the_worker_is_closed_afterwards_unless_the_daemon_shares_it(self) -> None:
        self.run_status()
        self.assertEqual(self.native.closed, 1)
        self.run_status(close_native=False)
        self.assertEqual(self.native.closed, 1, "the daemon's worker is shared with agents and must stay open")

    def test_the_worker_is_closed_even_when_the_ping_fails(self) -> None:
        self.native.ping_error = RuntimeError("boom")
        self.run_status()
        self.assertEqual(self.native.closed, 1)

    def test_a_missing_prlsrvctl_is_reported_in_the_document(self) -> None:
        self.prlsrvctl[("prlsrvctl", "info", "-j")] = RuntimeError("Parallels executable not found: 'prlsrvctl'")
        parallels = self.run_status()["parallels"]
        self.assertIn("not found", parallels["error"])
        self.assertNotIn("version", parallels)

    def test_status_includes_edition_when_present_in_server_info(self) -> None:
        self.prlsrvctl[("prlsrvctl", "info", "-j")] = CommandResult(
            ("prlsrvctl",), 0, json.dumps({"Version": "26.0.1", "Edition": "pro"}), ""
        )
        self.assertEqual(self.run_status()["parallels"]["edition"], "pro")

    def test_status_json_is_this_document(self) -> None:
        data = self.json_out("status", "--json")
        self.assertEqual(set(data), {"version", "parallels", "policy", "vms"})
        self.assertEqual([vm["name"] for vm in data["vms"]], ["Ubuntu Dev", "Windows 11"])

    def test_the_human_summary(self) -> None:
        self.policy.update_vm(WINDOWS, paused=True)
        self.policy.update(lambda p: setattr(p, "manage_all_vms", True))
        self.secrets.has_password.side_effect = lambda uuid: uuid == UBUNTU
        code, out, err = self.cli("status")
        self.assertEqual(code, 0, err)
        lines = out.splitlines()
        self.assertTrue(lines[0].startswith(f"VMBridge {__version__}"))
        self.assertTrue(lines[0].endswith("Parallels 26.0.1, SDK ok"))
        self.assertEqual(lines[1], "Manage all VMs: on   Agents paused: no")
        ubuntu = next(line for line in lines if "Ubuntu Dev" in line)
        windows = next(line for line in lines if "Windows 11" in line)
        self.assertIn("running", ubuntu)
        self.assertIn("linux", ubuntu)
        self.assertIn("tools=installed", ubuntu)
        self.assertTrue(ubuntu.rstrip().endswith("control password"))
        self.assertIn("PAUSED", windows)
        self.assertIn("tools=unknown", windows)

    def test_the_human_summary_names_the_sdk_problem(self) -> None:
        self.native.ping_error = RuntimeError("no SDK here")
        _, out, _ = self.cli("status")
        self.assertIn("SDK unavailable: no SDK here", out.splitlines()[0])

    def test_the_human_summary_flags_inside_agents_and_missing_control(self) -> None:
        self.policy.update_vm(UBUNTU, agent_control=False, inside_agent=True)
        _, out, _ = self.cli("status")
        ubuntu = next(line for line in out.splitlines() if "Ubuntu Dev" in line)
        self.assertIn("no-control", ubuntu)
        self.assertIn("inside-agent", ubuntu)


class NotesAndJobsCommandTests(CliTestCase):
    def test_notes_show_and_clear(self) -> None:
        from parallels_mcp.notes import add_note

        add_note(UBUNTU, "keep this")
        code, out, err = self.cli("notes", "show", "Ubuntu Dev", "--json")
        self.assertEqual(code, 0, err)
        self.assertIn("keep this", out)
        code, out, err = self.cli("notes", "clear", "Ubuntu Dev", "--json")
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["cleared"], 1)
        code, out, err = self.cli("notes", "show", "Ubuntu Dev", "--json")
        self.assertEqual(json.loads(out)["notes"], [])

    def test_jobs_list_and_prune(self) -> None:
        seen: dict[str, Any] = {}

        class Jobs:
            async def summarize(self, uuid: str | None = None, *, limit: int = 50, offset: int = 0) -> dict[str, Any]:
                seen["list"] = (uuid, limit, offset)
                return {"jobs": [], "total": 0, "limit": limit, "offset": offset, "partial": False, "more": False}

            async def prune(self, *, older_than_hours: float, uuid: str | None = None, job_ids: list[str] | None = None) -> dict[str, Any]:
                seen["prune"] = (older_than_hours, uuid, job_ids)
                return {"removed": ["job-1"], "kept": [], "older_than_hours": older_than_hours}

        self.services.jobs = Jobs()
        code, out, err = self.cli("jobs", "list", "--json")
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["jobs"], [])
        self.assertEqual(seen["list"], (None, 50, 0))
        code, out, err = self.cli("jobs", "prune", "--hours", "3", "--vm", "Ubuntu Dev", "--json")
        self.assertEqual(code, 0, err)
        self.assertEqual(seen["prune"], (3.0, UBUNTU, None))
        self.assertEqual(json.loads(out)["removed"], ["job-1"])


if __name__ == "__main__":
    unittest.main()
