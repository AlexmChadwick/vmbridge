import asyncio
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from parallels_mcp import connect
from parallels_mcp.clipboard import CLIPBOARD_INSTALL
from parallels_mcp.desktop import NO_DESKTOP_SESSION, WMCTRL_INSTALL
from parallels_mcp.doctor import DoctorReport, check_client_configs, check_guest, check_host, run_doctor_report
from parallels_mcp.guest import GuestExecResult, GuestSession
from tests.prl_guard import live_host_requested

_LIVE_HOST = live_host_requested()
_LIVE_HOST_REASON = "calls prlctl on the host; set VMB_LIVE_HOST=1 to run against a live Parallels install"


class DoctorTests(unittest.TestCase):
    @unittest.skipUnless(_LIVE_HOST, _LIVE_HOST_REASON)
    def test_check_host_structure(self) -> None:
        checks = asyncio.run(check_host())
        self.assertIsInstance(checks, list)
        self.assertTrue(len(checks) >= 4)
        names = {c.name for c in checks}
        self.assertIn("Host OS", names)
        self.assertIn("Python Version", names)
        self.assertIn("Parallels CLI", names)
        self.assertIn("Claude Code", names)
        self.assertIn("Codex", names)
        self.assertIn("Cursor", names)

    @unittest.skipUnless(_LIVE_HOST, _LIVE_HOST_REASON)
    def test_run_doctor_report(self) -> None:
        report = asyncio.run(run_doctor_report())
        self.assertIsInstance(report, DoctorReport)
        self.assertIsInstance(report.host_checks, list)
        self.assertIsInstance(report.guest_checks, list)
        self.assertIsInstance(report.all_ok, bool)


class _Vms:
    def __init__(self, family: str) -> None:
        self.family = family

    async def is_windows(self, _vm: str) -> bool:
        return self.family == "windows"

    async def os_family(self, _vm: str) -> str:
        return self.family


class _Guest:
    def __init__(self, family: str, session: GuestSession | None, commands: dict[str, str]) -> None:
        self.vms = _Vms(family)
        self._session = session
        self.commands = commands

    async def session(self, _vm: str) -> GuestSession | None:
        return self._session

    async def execute(self, vm: str, command: list[str], **_kwargs: object) -> GuestExecResult:
        script = " ".join(command)
        stdout = ""
        ok = False
        for needle, answer in self.commands.items():
            if needle in script:
                stdout = answer
                ok = True
                break
        return GuestExecResult(
            vm=vm, uuid=vm, command=command, returncode=0 if ok else 1, ok=ok, stdout=stdout, stderr=""
        )


class LinuxDesktopDoctorTests(unittest.TestCase):
    def test_a_linux_guest_reports_a_missing_session_and_the_install_commands(self) -> None:
        guest = _Guest(
            "linux",
            GuestSession(user="dev", uid=1000, home="/home/dev", signed_in=False),
            {"uname": "Linux 6.8 x86_64"},
        )
        checks = {item.name: item for item in asyncio.run(check_guest(guest, "ubuntu"))}  # type: ignore[arg-type]
        self.assertEqual(checks["Desktop session"].status, "WARN")
        self.assertIn(NO_DESKTOP_SESSION, checks["Desktop session"].detail)
        self.assertEqual(checks["Window list (wmctrl)"].detail, WMCTRL_INSTALL)
        self.assertEqual(checks["Clipboard tools"].detail, CLIPBOARD_INSTALL)

    def test_a_logged_in_linux_guest_with_the_tools_passes(self) -> None:
        guest = _Guest(
            "linux",
            GuestSession(user="dev", uid=1000, home="/home/dev", signed_in=True, session_type="wayland"),
            {"uname": "Linux 6.8 x86_64", "wmctrl": "/usr/bin/wmctrl", "wl-paste": "/usr/bin/wl-paste"},
        )
        checks = {item.name: item for item in asyncio.run(check_guest(guest, "ubuntu"))}  # type: ignore[arg-type]
        self.assertEqual(checks["Desktop session"].status, "PASS")
        self.assertEqual(checks["Window list (wmctrl)"].status, "PASS")
        self.assertEqual(checks["Clipboard tools"].status, "PASS")
        self.assertEqual(checks["Window list (wmctrl)"].detail, "/usr/bin/wmctrl")

    def test_a_macos_guest_is_not_asked_for_wmctrl(self) -> None:
        guest = _Guest(
            "macos",
            GuestSession(user="dev", uid=501, home="/Users/dev", signed_in=True, session_type="aqua"),
            {"uname": "Darwin 24.0 arm64"},
        )
        names = {item.name for item in asyncio.run(check_guest(guest, "mac"))}  # type: ignore[arg-type]
        self.assertNotIn("Window list (wmctrl)", names)
        self.assertNotIn("Clipboard tools", names)


class ClientConfigDoctorTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.install = self.home / "bin" / "vmbridge"
        self.install.parent.mkdir()
        self.install.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        self.install.chmod(0o755)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def checks(self) -> dict[str, object]:
        found = check_client_configs(str(self.home), str(self.install))
        return {item.name: item for item in found}

    def write(self, relative: str, text: str) -> Path:
        path = self.home / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def test_missing_configs_name_the_path_and_the_fix_and_write_nothing(self) -> None:
        before = sorted(self.home.rglob("*"))
        checks = self.checks()
        self.assertEqual(sorted(self.home.rglob("*")), before)
        for name, agent, relative in (
            ("Claude Code", "claude-code", ".claude.json"),
            ("Codex", "codex", ".codex/config.toml"),
            ("Cursor", "cursor", ".cursor/mcp.json"),
        ):
            item = checks[name]
            self.assertEqual(item.status, "WARN")
            self.assertIn(str(self.home / relative), item.detail)
            self.assertIn(f"Fix: vmbridge connect {agent}", item.detail)
            self.assertNotIn("\n", item.detail)

    def test_a_config_that_does_not_parse_fails_and_is_left_unchanged(self) -> None:
        path = self.write(".claude.json", "{")
        before = path.read_bytes()
        item = self.checks()["Claude Code"]
        self.assertEqual(item.status, "FAIL")
        self.assertIn(str(path), item.detail)
        self.assertIn("does not parse", item.detail)
        self.assertIn("Fix: vmbridge connect claude-code", item.detail)
        self.assertEqual(path.read_bytes(), before)

    def test_a_parsed_file_without_a_server_warns(self) -> None:
        path = self.write(".cursor/mcp.json", '{"mcpServers": {"other": {"command": "echo"}}}\n')
        item = self.checks()["Cursor"]
        self.assertEqual(item.status, "WARN")
        self.assertIn(str(path), item.detail)
        self.assertIn("no VMBridge server", item.detail)
        self.assertNotIn("parallels server", item.detail)
        self.assertEqual(path.read_text(encoding="utf-8"), '{"mcpServers": {"other": {"command": "echo"}}}\n')

    def test_an_absolute_command_for_this_install_passes_including_json_comments(self) -> None:
        path = self.write(
            ".claude.json",
            '{\n  // kept\n  "mcpServers": {"parallels": {"command": "%s", "args": []}}\n}\n' % self.install,
        )
        item = self.checks()["Claude Code"]
        self.assertEqual(item.status, "PASS", item.detail)
        self.assertIn(str(path), item.detail)
        self.assertIn(str(self.install), item.detail)
        self.assertNotIn("Fix:", item.detail)

    def test_a_different_command_names_both_paths(self) -> None:
        other = self.home / "bin" / "other"
        other.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        other.chmod(0o755)
        self.write(".cursor/mcp.json", '{"mcpServers": {"parallels": {"command": "%s"}}}\n' % other)
        item = self.checks()["Cursor"]
        self.assertEqual(item.status, "WARN")
        self.assertIn(str(other), item.detail)
        self.assertIn(str(self.install), item.detail)
        self.assertIn("Fix: vmbridge connect cursor", item.detail)

    def test_a_local_daemon_url_passes_and_a_remote_url_does_not(self) -> None:
        path = self.write(".cursor/mcp.json", '{"mcpServers": {"parallels": {"url": "http://127.0.0.1:7865/mcp"}}}\n')
        item = self.checks()["Cursor"]
        self.assertEqual(item.status, "PASS", item.detail)
        self.assertIn("http://127.0.0.1:7865/mcp", item.detail)
        path.write_text('{"mcpServers": {"parallels": {"url": "https://example.com/mcp"}}}\n', encoding="utf-8")
        item = self.checks()["Cursor"]
        self.assertEqual(item.status, "WARN")
        self.assertIn("https://example.com/mcp", item.detail)
        self.assertIn(str(self.install), item.detail)

    def test_codex_toml_matches_this_install_and_a_broken_file_fails(self) -> None:
        path = self.write(".codex/config.toml", f'[mcp_servers.parallels]\ncommand = "{self.install}"\n')
        item = self.checks()["Codex"]
        self.assertEqual(item.status, "PASS", item.detail)
        self.assertIn(str(path), item.detail)
        path.write_text("[mcp_servers.parallels]\ncommand =\n", encoding="utf-8")
        before = path.read_bytes()
        item = self.checks()["Codex"]
        self.assertEqual(item.status, "FAIL")
        self.assertIn("does not parse", item.detail)
        self.assertEqual(path.read_bytes(), before)

    def test_python_310_toml_fallback_still_reads_the_command(self) -> None:
        self.write(".codex/config.toml", f'[mcp_servers.parallels]\ncommand = "{self.install}"\n')
        with mock.patch.object(connect, "_tomllib", None):
            item = self.checks()["Codex"]
        self.assertEqual(item.status, "PASS", item.detail)

    def test_the_module_entry_connect_writes_for_this_interpreter_passes(self) -> None:
        # `vmbridge connect claude-code` from the app writes `<bundled python3> -B -P -m parallels_mcp`.
        import json as _json
        import sys as _sys

        entry = {"command": _sys.executable, "args": ["-B", "-P", "-m", "parallels_mcp"]}
        self.write(".claude.json", _json.dumps({"mcpServers": {"parallels": entry}}))
        found = {item.name: item for item in check_client_configs(str(self.home), None)}
        self.assertEqual(found["Claude Code"].status, "PASS", found["Claude Code"].detail)

    def test_a_module_entry_for_another_interpreter_still_warns(self) -> None:
        import json as _json

        other = self.home / "other" / "python3"
        other.parent.mkdir()
        other.write_text("#!/bin/sh\n", encoding="utf-8")
        other.chmod(0o755)
        entry = {"command": str(other), "args": ["-B", "-P", "-m", "parallels_mcp"]}
        self.write(".claude.json", _json.dumps({"mcpServers": {"parallels": entry}}))
        self.assertEqual(self.checks()["Claude Code"].status, "WARN")

    def test_a_bare_vmbridge_name_matches_the_one_on_path(self) -> None:
        self.write(".claude.json", '{"mcpServers": {"parallels": {"command": "vmbridge"}}}\n')
        with mock.patch.dict(os.environ, {"PATH": str(self.install.parent)}):
            item = self.checks()["Claude Code"]
        self.assertEqual(item.status, "PASS", item.detail)
