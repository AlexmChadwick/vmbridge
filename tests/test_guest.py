import asyncio
import unittest
from pathlib import Path
from typing import Any

import shlex

from parallels_mcp.guest import GuestService, GuestSessionError, parse_session, shell_argv, to_guest_path
from parallels_mcp.prl import CommandResult
from parallels_mcp.vm import VmService
from tests.isolation_home import default_vm_home


def _with_status_rows(responses: dict[tuple[str, ...], Any], *, os: str = "ubuntu-22.04") -> dict[tuple[str, ...], Any]:
    """Add list -i rows with a readable config.pvs home for isolation checks."""

    rows = responses.get(("list", "-a", "-j"))
    if not rows:
        return responses
    row = dict(rows[0])
    uuid = str(row.get("uuid", "11111111-1111-1111-1111-111111111111")).strip("{}")
    detail = {
        **row,
        "uuid": uuid,
        "OS": os,
        "Home": default_vm_home(),
    }
    out = dict(responses)
    out[("list", "-i", "-j", uuid)] = [detail]
    return out


class FakeRunner:
    def __init__(self, responses: dict[tuple[str, ...], Any]) -> None:
        self.responses = responses
        self.calls: list[tuple[tuple[str, ...], float]] = []

    async def __call__(self, *args: str, timeout: float) -> Any:
        self.calls.append((args, timeout))
        response = self.responses[args]
        return response() if callable(response) else response


class GuestServiceTests(unittest.TestCase):
    def test_linux_exec_runs_as_signed_in_user_with_quoted_argv(self) -> None:
        """Parallels joins guest argv with spaces and runs it with bash -c, so the
        service must quote it into one argument and drop root to the desktop user."""

        discovery = FakeRunner(
            _with_status_rows(
                {
                    ("list", "-a", "-j"): [
                        {
                            "uuid": "{11111111-1111-1111-1111-111111111111}",
                            "status": "running",
                            "name": "Ubuntu Linux",
                        }
                    ]
                }
            )
        )
        calls: list[tuple[str, ...]] = []

        async def runner(*args: str, timeout: float, stdin=None) -> CommandResult:
            calls.append(args)
            if "loginctl" in args[2]:
                return CommandResult(args=args, returncode=0, stdout="session jarodwong 1000 /home/jarodwong wayland - wayland-0\n", stderr="")
            return CommandResult(args=args, returncode=0, stdout="jarodwong\n", stderr="")

        service = GuestService(VmService(discovery), runner)
        result = asyncio.run(service.execute("Ubuntu Linux", ["printf", "%s|", "a b", "$(rm -rf ~)"]))
        self.assertEqual(result.stdout, "jarodwong")
        self.assertEqual(result.ran_as, "jarodwong")
        exec_args = calls[-1]
        self.assertEqual(exec_args[:2], ("exec", "11111111-1111-1111-1111-111111111111"))
        self.assertEqual(len(exec_args), 3, "argv must reach prlctl as one shell-quoted argument")
        words = shlex.split(exec_args[2])
        self.assertEqual(words[:4], ["runuser", "-u", "jarodwong", "--"])
        self.assertIn("WAYLAND_DISPLAY=wayland-0", words)
        self.assertEqual(words[-4:], ["printf", "%s|", "a b", "$(rm -rf ~)"])

    def test_linux_admin_runs_as_root(self) -> None:
        discovery = FakeRunner(
            _with_status_rows(
                {("list", "-a", "-j"): [{"uuid": "11111111-1111-1111-1111-111111111111", "status": "running", "name": "Ubuntu"}]}
            )
        )
        calls: list[tuple[str, ...]] = []

        async def runner(*args: str, timeout: float, stdin=None) -> CommandResult:
            calls.append(args)
            return CommandResult(args=args, returncode=0, stdout="root\n", stderr="")

        service = GuestService(VmService(discovery), runner)
        result = asyncio.run(service.execute("Ubuntu", ["whoami"], admin=True))
        self.assertEqual(result.ran_as, "root")
        self.assertEqual(len(calls), 1, "admin needs no session lookup")
        self.assertEqual(shlex.split(calls[0][2])[-1], "whoami")
        self.assertNotIn("runuser", calls[0][2])

    def test_exec_windows_omits_current_user(self) -> None:
        discovery = FakeRunner(
            _with_status_rows(
                {
                    ("list", "-a", "-j"): [
                        {
                            "uuid": "{11111111-1111-1111-1111-111111111111}",
                            "status": "running",
                            "name": "Windows 11",
                        }
                    ]
                },
                os="win-11",
            )
        )
        execution = FakeRunner(
            {
                ("exec", "11111111-1111-1111-1111-111111111111", "whoami"): CommandResult(
                    args=("prlctl", "exec"),
                    returncode=0,
                    stdout="nt authority\\system\r\n",
                    stderr="",
                )
            }
        )
        service = GuestService(VmService(discovery), execution)
        result = asyncio.run(service.execute("Windows 11", ["whoami"]))
        self.assertEqual(result.stdout, "nt authority\\system")
        self.assertEqual(execution.calls[0][0], ("exec", "11111111-1111-1111-1111-111111111111", "whoami"))

    def test_exec_with_explicit_root_user(self) -> None:
        discovery = FakeRunner(
            _with_status_rows(
                {
                    ("list", "-a", "-j"): [
                        {
                            "uuid": "{11111111-1111-1111-1111-111111111111}",
                            "status": "running",
                            "name": "Ubuntu",
                        }
                    ]
                }
            )
        )
        execution = FakeRunner(
            {
                ("exec", "11111111-1111-1111-1111-111111111111", "whoami"): CommandResult(
                    args=("prlctl", "exec"),
                    returncode=0,
                    stdout="root\n",
                    stderr="",
                )
            }
        )
        service = GuestService(VmService(discovery), execution)
        result = asyncio.run(service.execute("Ubuntu", ["whoami"], user="root"))
        self.assertEqual(result.stdout, "root")
        self.assertEqual(result.ran_as, "root")

    def test_to_guest_path_windows_and_linux(self) -> None:
        fake_home = Path("/Users/developer")
        fake_file = fake_home / "projects" / "test.txt"

        win_path = to_guest_path(fake_file, host_home=fake_home, is_windows=True)
        self.assertEqual(win_path, r"\\Mac\Home\projects\test.txt")

        linux_path = to_guest_path(fake_file, host_home=fake_home, is_windows=False)
        self.assertEqual(linux_path, "/media/psf/Home/projects/test.txt")

    def test_exec_retries_transient_failure(self) -> None:
        discovery = FakeRunner(
            _with_status_rows(
                {
                    ("list", "-a", "-j"): [
                        {
                            "uuid": "{11111111-1111-1111-1111-111111111111}",
                            "status": "running",
                            "name": "Windows 11",
                        }
                    ]
                },
                os="win-11",
            )
        )
        attempts = 0

        async def flaky_runner(*args: str, timeout: float) -> CommandResult:
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                return CommandResult(
                    args=("prlctl", *args),
                    returncode=1,
                    stdout="",
                    stderr="Failed to connect to Parallels Tools\n",
                )
            return CommandResult(
                args=("prlctl", *args),
                returncode=0,
                stdout="recovered\n",
                stderr="",
            )

        service = GuestService(VmService(discovery), flaky_runner)
        result = asyncio.run(service.execute("Windows 11", ["echo", "test"], retries=1, retry_delay_s=0.01))
        self.assertTrue(result.ok)
        self.assertEqual(result.stdout, "recovered")
        self.assertEqual(attempts, 2)

    def test_linux_without_desktop_session_uses_first_account(self) -> None:
        discovery = FakeRunner(
            _with_status_rows(
                {("list", "-a", "-j"): [{"uuid": "11111111-1111-1111-1111-111111111111", "status": "running", "name": "Ubuntu"}]}
            )
        )
        calls: list[tuple[str, ...]] = []

        async def runner(*args: str, timeout: float, stdin=None) -> CommandResult:
            calls.append(args)
            if "loginctl" in args[2]:
                return CommandResult(args=args, returncode=0, stdout="nosession dev 1000 /home/dev\n", stderr="")
            return CommandResult(args=args, returncode=0, stdout="dev\n", stderr="")

        service = GuestService(VmService(discovery), runner)
        result = asyncio.run(service.execute("Ubuntu", ["whoami"]))
        self.assertTrue(result.ok)
        self.assertEqual(result.ran_as, "dev")
        self.assertIn("nobody is signed in", result.note or "")
        self.assertEqual(shlex.split(calls[-1][2])[:4], ["runuser", "-u", "dev", "--"])

    def test_transient_invalid_argument_is_retried(self) -> None:
        """PD 27 fails ~5-10% of back-to-back execs before running them."""

        discovery = FakeRunner(
            _with_status_rows(
                {("list", "-a", "-j"): [{"uuid": "11111111-1111-1111-1111-111111111111", "status": "running", "name": "Ubuntu"}]}
            )
        )
        attempts = 0

        async def runner(*args: str, timeout: float, stdin=None) -> CommandResult:
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                return CommandResult(args=args, returncode=255, stdout="", stderr="PrlJob_GetResult: Invalid argument. An invalid argument was passed.\n")
            return CommandResult(args=args, returncode=0, stdout="ok\n", stderr="")

        service = GuestService(VmService(discovery), runner)
        result = asyncio.run(service.execute("Ubuntu", ["true"], admin=True, retry_delay_s=0.01))
        self.assertTrue(result.ok)
        self.assertEqual(attempts, 2)

    def test_run_shell_wraps_script_for_each_family(self) -> None:
        self.assertEqual(shell_argv("ls | wc -l", family="linux")[:2], ["/bin/bash", "-lc"])
        self.assertEqual(shell_argv("ls", family="macos")[:2], ["/bin/zsh", "-lc"])
        win = shell_argv("Get-Date", family="windows", cwd=r"C:\Temp", env={"A": "it's"})
        self.assertEqual(win[0], "powershell.exe")
        self.assertIn("Set-Location -LiteralPath 'C:\\Temp'", win[-1])
        self.assertIn("$env:A = 'it''s'", win[-1])
        linux = shell_argv("echo $A", family="linux", cwd="/tmp/x y", env={"A": "1 2"})
        self.assertIn("export A='1 2'", linux[-1])
        self.assertIn("cd -- '/tmp/x y'", linux[-1])
        with self.assertRaises(ValueError):
            shell_argv("x", family="linux", env={"BAD-NAME": "1"})

    def _linux(self, status: str = "running") -> tuple[GuestService, list[tuple[str, ...]]]:
        discovery = FakeRunner(
            _with_status_rows(
                {("list", "-a", "-j"): [{"uuid": "11111111-1111-1111-1111-111111111111", "status": status, "name": "Ubuntu"}]}
            )
        )
        calls: list[tuple[str, ...]] = []

        async def runner(*args: str, timeout: float, stdin=None) -> CommandResult:
            calls.append(args)
            text = getattr(runner, "stdout", "session dev 1000 /home/dev wayland - wayland-0\n")
            code = getattr(runner, "code", 0)
            err = getattr(runner, "stderr", "")
            return CommandResult(args=args, returncode=code, stdout=text, stderr=err)

        return GuestService(VmService(discovery), runner), calls

    def test_an_empty_session_lookup_is_not_no_user(self) -> None:
        service, calls = self._linux()
        service._runner.stdout = "\n"  # type: ignore[attr-defined]
        with self.assertRaises(GuestSessionError) as caught:
            asyncio.run(service.session("Ubuntu"))
        self.assertNotIn("no regular user", str(caught.exception))
        self.assertEqual(len(calls), 4)

    def test_an_explicit_none_means_there_is_no_regular_account(self) -> None:
        service, calls = self._linux()
        service._runner.stdout = "none\n"  # type: ignore[attr-defined]
        self.assertIsNone(asyncio.run(service.session("Ubuntu")))
        self.assertEqual(len(calls), 1)
        with self.assertRaisesRegex(GuestSessionError, "no regular user account"):
            asyncio.run(service.execute("Ubuntu", ["whoami"]))

    def test_a_paused_vm_is_refused_before_exec(self) -> None:
        service, calls = self._linux("paused")
        with self.assertRaisesRegex(RuntimeError, "paused"):
            asyncio.run(service.execute("Ubuntu", ["whoami"], admin=True))
        self.assertEqual(calls, [])

    def test_run_shell_uses_umask_022_and_names_a_missing_shell(self) -> None:
        service, calls = self._linux()
        asyncio.run(service.run_shell("Ubuntu", "echo hi"))
        body = calls[-1][2]
        self.assertIn("umask 022", body)
        self.assertTrue(shlex.split(body)[0] in {"runuser", "sudo"})
        asyncio.run(service.run_shell("Ubuntu", "echo hi", shell="zsh"))
        self.assertIn("zsh is not installed in the guest", calls[-1][2])

    def test_parse_session(self) -> None:
        s = parse_session("noise\nsession ana 1001 /home/ana x11 :0 -\n")
        self.assertEqual((s.user, s.uid, s.home, s.signed_in, s.x_display, s.wayland_display), ("ana", 1001, "/home/ana", True, ":0", None))
        n = parse_session("nosession bob 1000 /home/bob")
        self.assertFalse(n.signed_in)
        self.assertIsNone(parse_session("none"))
