"""Background jobs: starting detached guest commands, polling their output and stopping them."""

import asyncio
import atexit
import base64
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest import mock

_HOME = tempfile.mkdtemp(prefix="pmcp-test-jobs-home-")
os.environ["PARALLELS_MCP_HOME"] = _HOME
os.environ["PARALLELS_MCP_NO_ELICIT"] = "1"
atexit.register(shutil.rmtree, _HOME, ignore_errors=True)

from parallels_mcp import files, jobs  # noqa: E402
from parallels_mcp.files import GuestFileService  # noqa: E402
from parallels_mcp.guest import GuestExecResult, GuestSession, ps_quote  # noqa: E402
from parallels_mcp.jobs import JobError, JobInfo, JobService, jobs_json  # noqa: E402
from parallels_mcp.paths import jobs_dir  # noqa: E402
from tests.isolation_home import default_vm_home  # noqa: E402

VM = "Build Box"
UUID = "11111111-1111-1111-1111-111111111111"
OTHER_UUID = "22222222-2222-2222-2222-222222222222"
USER_SESSION = GuestSession(user="dev", uid=1000, home="/home/dev", signed_in=True)
WIN_JOBS = r"C:\ProgramData\VMBridge\jobs"
OLD_WIN_JOBS = r"C:\ProgramData\ParallelsProMCP\jobs"


def reply(
    stdout: str = "",
    stderr: str = "",
    returncode: int = 0,
    ran_as: str | None = "dev",
    note: str | None = None,
) -> GuestExecResult:
    return GuestExecResult(
        vm=VM,
        uuid=UUID,
        command=["fake"],
        returncode=returncode,
        ok=returncode == 0,
        stdout=stdout,
        stderr=stderr,
        ran_as=ran_as,
        note=note,
    )


def b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def ps_literals_removed(script: str) -> str:
    """`script` with every single-quoted PowerShell literal replaced by LITERAL ('' inside one is an escaped quote)."""
    return re.sub(r"'(?:[^']|'')*'", "LITERAL", script)


def powershell_problems(script: str) -> list[str]:
    """Why `script` would not work as one line of Windows PowerShell 5.1 passed as a -Command argument.

    There is no Windows machine (and often no pwsh) in the test loop, so this is the next best thing to
    parsing it: a cheap structural check for the mistakes that are easy to make by hand. Empty list: none found.
    """
    problems: list[str] = []
    if "\n" in script or "\r" in script:
        problems.append("it must be one line")
    if '"' in script:
        problems.append("it must not contain a double quote")
    bare = ps_literals_removed(script)
    if "'" in bare:
        problems.append("a single-quoted literal is not closed")
    openers = {")": "(", "]": "[", "}": "{"}
    stack: list[str] = []
    for char in bare:
        if char in "([{":
            stack.append(char)
        elif char in openers:
            if not stack or stack.pop() != openers[char]:
                problems.append(f"unbalanced {char!r}")
                stack.clear()
                break
    if stack:
        problems.append(f"unclosed {stack[-1]!r}")
    for text in ("&&", "||", "??", "?.", "-Parallel"):
        if text in bare:
            problems.append(f"{text} needs PowerShell 7")
    if re.search(r"\s\?\s", bare):
        problems.append("the ternary operator needs PowerShell 7")
    if re.search(r"\$(pid|input|args|error|home|host|matches|this|true|false|null|_)\s*=(?!=)", bare, re.IGNORECASE):
        problems.append("it assigns to an automatic variable")
    return problems


class FakeVms:
    def __init__(self, family: str) -> None:
        self.family = family

    async def resolve(self, vm: str) -> str:
        return UUID

    async def os_family(self, vm: str) -> str:
        return self.family

    async def status(self, vm: str) -> Any:
        return SimpleNamespace(uuid=UUID, status="running", os=self.family, home_path=default_vm_home())


class FakeGuest:
    """A guest that understands the job scripts: it answers by *which script* it was asked to run."""

    def __init__(self, family: str = "linux", session: GuestSession | None = USER_SESSION) -> None:
        self.vms = FakeVms(family)
        self._session = session
        self.session_calls = 0
        self.executed: list[tuple[str, list[str], dict[str, Any]]] = []
        self.shells: list[tuple[str, str, dict[str, Any]]] = []
        self.output = b""  # what the job has written to its output file so far
        self.out_missing = False
        self.rm_failures = 0
        self.state = "running"  # what the status script prints
        self.state_for: dict[str, str] = {}
        self.start_reply = reply("4242")
        self.stop_reply = reply("stopped")
        self.start_error: BaseException | None = None
        self.batch_error: BaseException | None = None
        self.installing = False

    def tools_install_pending(self, uuid: str) -> bool:
        return self.installing

    async def _require_commandable(self, uuid: str, **kwargs: Any) -> None:
        return None

    async def session(self, vm: str, *, fresh: bool = False, **_kwargs: Any) -> GuestSession | None:
        self.session_calls += 1
        return self._session

    def _read(self, offset: int, limit: int) -> GuestExecResult:
        if self.out_missing:
            return reply(stderr="No such file: out", returncode=2)
        return reply(f"{len(self.output)}\n{b64(self.output[offset:offset + limit])}")

    async def execute(self, vm: str, command: list[str], **kwargs: Any) -> GuestExecResult:
        self.executed.append((vm, command, kwargs))
        if command and command[0] == "rm":
            if self.rm_failures:
                self.rm_failures -= 1
                return reply(stderr="busy", returncode=1)
            return reply("")
        script = command[2]
        if script == jobs._START_POSIX:
            if self.start_error is not None:
                raise self.start_error
            return self.start_reply
        if script == jobs._BATCH_POSIX and self.batch_error is not None:
            raise self.batch_error
        if script == jobs._STATUS_POSIX:
            return reply(self.state_for.get(command[4], self.state))
        if script == jobs._BATCH_POSIX:
            lines = []
            for directory in command[4:]:
                job_id = directory.rstrip("/").rsplit("/", 1)[-1]
                line = self.state_for.get(directory, self.state)
                lines.append(f"{job_id} missing" if line == "missing" else f"{job_id} {line}")
            return reply("\n".join(lines))
        if script == jobs._STOP_POSIX:
            return self.stop_reply
        if script == jobs._COLLECT_POSIX:
            directory = command[4]
            line = self.state_for.get(directory, self.state)
            if str(line).startswith("exited") and not self.out_missing:
                parts = str(line).split()
                code = parts[1] if len(parts) > 1 else "0"
                flag = "1" if len(self.output) > 7000 else "0"
                body = self.output[-7000:].decode("utf-8", errors="replace")
                return reply(f"{body}\nPMCP_INLINE\n{code}\n{flag}\nPMCP_END\n")
            return reply(str(line))
        if script == files._READ_POSIX:
            return self._read(int(command[5]), int(command[6]))
        raise AssertionError(f"unexpected guest command {command[:4]}")

    async def run_shell(self, vm: str, script: str, **kwargs: Any) -> GuestExecResult:
        self.shells.append((vm, script, kwargs))
        if "[IO.File]::Open" in script:
            offset = int(re.search(r"Seek\((\d+)", script).group(1))
            limit = int(re.search(r"byte\[\] (\d+)", script).group(1))
            if self.out_missing:
                return reply(stderr="No such file", returncode=2)
            return reply(f"{len(self.output)}\r\n{b64(self.output[offset:offset + limit])}")
        if "taskkill" in script:
            return self.stop_reply
        if "Start-Process" in script:
            return self.start_reply
        return reply(self.state)  # the status script


class JobTestCase(unittest.IsolatedAsyncioTestCase):
    family = "linux"

    def setUp(self) -> None:
        self.home = Path(tempfile.mkdtemp(prefix="pmcp-test-jobs-"))
        self.addCleanup(shutil.rmtree, self.home, ignore_errors=True)
        env = mock.patch.dict(os.environ, {"PARALLELS_MCP_HOME": str(self.home), "PARALLELS_MCP_NO_ELICIT": "1"})
        env.start()
        self.addCleanup(env.stop)
        self.guest = FakeGuest(self.family)
        self.service = JobService(self.guest, GuestFileService(self.guest))  # type: ignore[arg-type]

    def registry_file(self, job_id: str) -> Path:
        return jobs_dir() / f"{job_id}.json"

    def write_registry(
        self, job_id: str, *, uuid: str = UUID, started_at: str = "2026-01-01T00:00:00Z", guest_dir: str | None = None, **extra: Any
    ) -> JobInfo:
        info = JobInfo(
            id=job_id,
            vm=VM,
            uuid=uuid,
            command="make",
            started_at=started_at,
            guest_dir=guest_dir or f"/var/tmp/pmcp-jobs/{job_id}",
            **extra,
        )
        self.registry_file(job_id).write_text(info.model_dump_json(), encoding="utf-8")
        return info

    async def started(self, command: str = "make test", **kwargs: Any) -> JobInfo:
        return await self.service.start(VM, command, **kwargs)

    def assertInOrder(self, text: str, *fragments: str) -> None:
        """Every fragment occurs in `text`, each one after the end of the previous one."""
        position = 0
        for fragment in fragments:
            found = text.find(fragment, position)
            self.assertNotEqual(found, -1, f"{fragment!r} is missing (or out of order) in:\n{text}")
            position = found + len(fragment)


class WindowsJobTestCase(JobTestCase):
    family = "windows"

    def windows_job(self, job_id: str = "job-4a4a4a4a", *, ran_as: str | None = "SYSTEM") -> JobInfo:
        """A registered job whose guest folder is where Windows jobs live."""
        return self.write_registry(job_id, ran_as=ran_as, guest_dir=rf"{WIN_JOBS}\{job_id}")

    def encoded_runner(self, script: str) -> str:
        match = re.search(r"'-EncodedCommand','([A-Za-z0-9+/=]+)'", script)
        self.assertIsNotNone(match, script)
        return base64.b64decode(match.group(1)).decode("utf-16-le")

    async def sent_scripts(self) -> dict[str, str]:
        """The first script each Windows job operation sends to the guest (what travels as a -Command argument)."""
        info = self.windows_job()
        scripts: dict[str, str] = {}
        for label, operation in (
            ("start", lambda: self.started("npm test")),
            ("status", lambda: self.service.status(info.id)),
            ("stop", lambda: self.service.stop(info.id)),
            ("force stop", lambda: self.service.stop(info.id, force=True)),
        ):
            self.guest.shells.clear()
            await operation()
            scripts[label] = self.guest.shells[0][1]
        return scripts


# ================================================================================================
# start
# ================================================================================================


class StartPosixTests(JobTestCase):
    async def test_a_job_gets_a_per_user_directory_and_a_registry_entry(self) -> None:
        info = await self.started("make test")
        self.assertRegex(info.id, r"^job-[0-9a-f]{8}$")
        self.assertEqual(info.guest_dir, f"/home/dev/.cache/pmcp-jobs/{info.id}")
        self.assertEqual((info.vm, info.uuid, info.command, info.pid, info.ran_as), (VM, UUID, "make test", 4242, "dev"))
        self.assertRegex(info.started_at, r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        path = self.registry_file(info.id)
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(json.loads(path.read_text(encoding="utf-8")), json.loads(info.model_dump_json()))

    async def test_the_start_script_gets_the_directory_and_the_command_as_arguments(self) -> None:
        info = await self.started("make test")
        vm, command, kwargs = self.guest.executed[0]
        self.assertEqual(vm, UUID)
        self.assertEqual(command[:4], ["sh", "-c", jobs._START_POSIX, "pmcp-job"])
        self.assertEqual(command[4], info.guest_dir)
        self.assertEqual(command[5], 'cd -- "$HOME" 2>/dev/null\nmake test')
        self.assertEqual(len(command), 6, "an empty polls argument is rejected by execute()")
        self.assertTrue(all(part.strip() for part in command))
        self.assertFalse(kwargs["admin"])

    async def test_cwd_and_env_become_a_preamble_to_the_command(self) -> None:
        await self.started("./run.sh", cwd="/srv/my app", env={"MSG": "it's $HOME", "N": "1 2"})
        body = self.guest.executed[0][1][5]
        lines = body.split("\n")
        self.assertEqual(lines[-1], "./run.sh")
        self.assertEqual(shlex.split(lines[0]), ["export", "MSG=it's $HOME"])
        self.assertEqual(shlex.split(lines[1]), ["export", "N=1 2"])
        self.assertEqual(shlex.split(lines[2]), ["cd", "--", "/srv/my app", "||", "exit", "1"])
        self.assertNotIn('cd -- "$HOME"', body, "an explicit cwd replaces the home-directory default")

    async def test_admin_jobs_live_in_var_tmp_and_never_consult_the_desktop_session(self) -> None:
        self.guest.start_reply = reply("77", ran_as="root")
        info = await self.started("apt-get update", admin=True)
        self.assertEqual(info.guest_dir, f"/var/tmp/pmcp-jobs/{info.id}")
        self.assertEqual(self.guest.session_calls, 0)
        self.assertTrue(self.guest.executed[0][2]["admin"])
        self.assertEqual((info.ran_as, info.pid), ("root", 77))

    async def test_without_a_desktop_user_the_job_directory_is_shared_tmp(self) -> None:
        for session in (None, GuestSession(user="root", uid=0, home="/", signed_in=False), GuestSession(user="x", uid=5, home="", signed_in=False)):
            with self.subTest(session=session):
                self.guest._session = session
                info = await self.started()
                self.assertEqual(info.guest_dir, f"/var/tmp/pmcp-jobs/{info.id}")

    async def test_a_trailing_slash_on_the_home_directory_is_not_doubled(self) -> None:
        self.guest._session = GuestSession(user="dev", uid=1000, home="/home/dev/", signed_in=True)
        info = await self.started()
        self.assertEqual(info.guest_dir, f"/home/dev/.cache/pmcp-jobs/{info.id}")

    async def test_each_job_gets_a_unique_id_and_registry_file(self) -> None:
        ids = {(await self.started()).id for _ in range(20)}
        self.assertEqual(len(ids), 20)
        self.assertEqual(len(list(jobs_dir().glob("*.json"))), 20)

    async def test_the_pid_is_the_last_line_of_output(self) -> None:
        self.guest.start_reply = reply("mkdir: note\n4242")
        self.assertEqual((await self.started()).pid, 4242)
        self.guest.start_reply = reply("no pid here")
        info = await self.started()
        self.assertIsNone(info.pid, "a job whose pid is unknown is still recorded")
        self.assertTrue(self.registry_file(info.id).exists())

    async def test_a_long_command_is_shortened_in_the_registry_but_run_in_full(self) -> None:
        command = "echo " + "x" * 3000
        info = await self.started(command)
        self.assertEqual(len(info.command), 2000)
        self.assertTrue(self.guest.executed[0][1][5].endswith(command))

    async def test_blank_commands_are_rejected_before_anything_runs(self) -> None:
        for command in ("", "   ", "\n\t"):
            with self.subTest(command=command):
                with self.assertRaisesRegex(ValueError, "must not be empty"):
                    await self.service.start(VM, command)
        self.assertEqual((self.guest.executed, self.guest.shells), ([], []))

    async def test_a_failed_start_raises_and_leaves_no_registry_entry(self) -> None:
        self.guest.start_reply = reply(stderr="mkdir: Permission denied", returncode=5)
        with self.assertRaisesRegex(JobError, "Permission denied"):
            await self.started()
        self.guest.start_reply = reply(returncode=5)
        with self.assertRaisesRegex(JobError, r"could not start the job \(exit 5\)"):
            await self.started()
        self.assertEqual(list(jobs_dir().glob("*.json")), [])

    async def test_the_vm_is_recorded_as_given_and_resolved_to_its_uuid(self) -> None:
        info = await self.service.start("build-box", "make")
        self.assertEqual((info.vm, info.uuid), ("build-box", UUID))

    async def test_invalid_environment_variable_names_are_rejected(self) -> None:
        # Fixed: POSIX jobs pasted the key unvalidated into "export KEY=value" (vm_run and Windows jobs always checked).
        for name in ("BAD NAME; touch /tmp/x", "A-B", "1ABC", "", "A=B", "A B", "$X", "A;B", "\u00c9T\u00c9", "a.b", "x\ny"):
            with self.subTest(name=name):
                with self.assertRaisesRegex(ValueError, "invalid environment variable name"):
                    await self.started("true", env={name: "1"})
        self.assertEqual(self.guest.executed, [], "nothing may reach the guest")
        self.assertEqual(list(jobs_dir().glob("*.json")), [], "and no job is recorded")

    async def test_ordinary_environment_variable_names_are_accepted(self) -> None:
        env = {"A": "1", "_x": "2", "PATH": "/bin", "a1_b2": "3", "MY_VAR": "4", "lower": "5"}
        await self.started("true", env=env)
        exports = [line for line in self.guest.executed[0][1][5].split("\n") if line.startswith("export ")]
        self.assertEqual([shlex.split(line)[1] for line in exports], [f"{k}={v}" for k, v in env.items()])

    async def test_an_invalid_name_among_valid_ones_rejects_the_whole_start(self) -> None:
        with self.assertRaises(ValueError):
            await self.started("true", env={"GOOD": "1", "bad-name": "2"})
        self.assertEqual(self.guest.executed, [])


    async def test_a_start_repair_note_reaches_the_finished_result(self) -> None:
        from parallels_mcp.guest import SESSION_REPAIRED_NOTE

        self.guest.start_reply = reply(
            "hello\nPMCP_INLINE\n0\n0\nPMCP_END\n",
            note=SESSION_REPAIRED_NOTE,
        )
        done = await self.service.run_bounded(VM, "echo hello", timeout_s=5, handoff_after_s=1, poll_s=0.01)
        self.assertTrue(done["ok"])
        self.assertIn("hello", done["stdout"])
        self.assertIn("turned vm isolation off again", (done.get("note") or "").lower())
        self.assertEqual(self.service._start_notes, {})



class StartWindowsTests(WindowsJobTestCase):
    async def test_a_windows_job_runs_hidden_in_programdata(self) -> None:
        self.guest.start_reply = reply("5120", ran_as="SYSTEM")
        info = await self.started("npm test", admin=True)
        self.assertEqual(info.guest_dir, rf"{WIN_JOBS}\{info.id}")
        self.assertNotIn("ParallelsPro", info.guest_dir)
        self.assertEqual((info.pid, info.ran_as), (5120, "SYSTEM"))
        self.assertEqual(self.guest.executed, [])
        _, script, kwargs = self.guest.shells[0]
        self.assertTrue(kwargs["admin"])
        self.assertIn(f"$d = '{info.guest_dir}'", script)
        self.assertIn("New-Item -ItemType Directory", script)
        self.assertIn("-WindowStyle Hidden", script)
        self.assertIn("Set-Content -LiteralPath (Join-Path $d 'script') -Value 'npm test'", script)
        self.assertIn("(Join-Path $d 'pid')", script)

    async def test_the_command_is_wrapped_to_record_its_output_and_exit_code(self) -> None:
        info = await self.started("Get-ChildItem 'C:\\it''s'")
        runner = self.encoded_runner(self.guest.shells[0][1])
        self.assertIn(f"$d = '{info.guest_dir}'", runner)
        self.assertIn("Get-ChildItem 'C:\\it''s'", runner)
        self.assertIn("Out-File -FilePath (Join-Path $d 'out')", runner)
        self.assertIn("Set-Content -LiteralPath (Join-Path $d 'exit') -Value $code", runner)

    async def test_cwd_and_env_are_applied_inside_the_job(self) -> None:
        await self.started("build.cmd", cwd=r"C:\src\app", env={"CI": "1", "NAME": "it's"})
        runner = self.encoded_runner(self.guest.shells[0][1])
        self.assertIn(r"Set-Location -LiteralPath 'C:\src\app'", runner)
        self.assertIn("$env:CI = '1'", runner)
        self.assertIn("$env:NAME = 'it''s'", runner)

    async def test_invalid_env_names_are_rejected_on_windows(self) -> None:
        with self.assertRaisesRegex(ValueError, "invalid environment variable name"):
            await self.started("x", env={"BAD-NAME": "1"})
        self.assertEqual(self.guest.shells, [])

    async def test_a_failed_windows_start_raises(self) -> None:
        self.guest.start_reply = reply(stderr="Access is denied", returncode=1)
        with self.assertRaisesRegex(JobError, "Access is denied"):
            await self.started()
        self.assertEqual(list(jobs_dir().glob("*.json")), [])

    async def test_the_process_creation_time_is_recorded_next_to_the_pid(self) -> None:
        # Fixed: only the pid was recorded. After a guest reboot pids are recycled, so status called whatever
        # process now had that pid "running" and stop killed it. The creation time makes the pid an identity.
        await self.started("npm test")
        script = self.guest.shells[0][1]
        self.assertIn("(Get-Process -Id ([int]$procId) -ErrorAction Stop).StartTime.ToUniversalTime().Ticks", script)
        self.assertIn(
            "$t = Get-JobStartTicks $p.Id; if ($t.Length -gt 0) { Set-Content -LiteralPath (Join-Path $d 'started') -Value $t }", script
        )
        # It is read for the process Start-Process returned, and written before the pid is.
        self.assertInOrder(script, "$p = Start-Process", "Get-JobStartTicks $p.Id", "(Join-Path $d 'started')", "(Join-Path $d 'pid') -Value $p.Id")

    async def test_the_pid_is_still_the_last_line_the_start_script_prints(self) -> None:
        await self.started("npm test")
        self.assertTrue(self.guest.shells[0][1].endswith("; $p.Id"))
        self.guest.start_reply = reply("WARNING: something\r\n5120\r\n", ran_as="SYSTEM")
        self.assertEqual((await self.started()).pid, 5120)

    async def test_a_creation_time_that_cannot_be_read_neither_fails_the_start_nor_writes_junk(self) -> None:
        await self.started("npm test")
        script = self.guest.shells[0][1]
        self.assertIn("catch { return '' }", script, "the helper answers '' instead of throwing")
        self.assertIn("if ($t.Length -gt 0)", script, "and nothing is written for ''")
        self.assertEqual(len(list(jobs_dir().glob("*.json"))), 1, "the job is still recorded")


# ================================================================================================
# status
# ================================================================================================


class StatusStateTests(JobTestCase):
    async def status(self, state_line: str, **kwargs: Any):
        info = self.write_registry("job-aaaa1111", ran_as="dev")
        self.guest.state = state_line
        return await self.service.status(info.id, **kwargs)

    async def test_running(self) -> None:
        status = await self.status("running")
        self.assertEqual((status.state, status.exit_code), ("running", None))

    async def test_exited_with_a_code(self) -> None:
        for line, code in (("exited 0", 0), ("exited 7", 7), ("exited 143", 143), ("exited -1", -1), ("exited   2  ", 2)):
            with self.subTest(line=line):
                status = await self.status(line)
                self.assertEqual((status.state, status.exit_code), ("exited", code))

    async def test_exited_without_a_readable_code(self) -> None:
        for line in ("exited", "exited abc", "exited 1.5"):
            with self.subTest(line=line):
                status = await self.status(line)
                self.assertEqual((status.state, status.exit_code), ("exited", None))

    async def test_unknown_and_garbage_states(self) -> None:
        for line in ("unknown", "", "bash: warning", "EXITED 3", "running-ish?"):
            with self.subTest(line=line):
                status = await self.status(line)
                self.assertEqual((status.state, status.exit_code), ("unknown", None))

    async def test_a_missing_guest_folder_explains_itself(self) -> None:
        status = await self.status("missing")
        self.assertEqual(status.state, "unknown")
        self.assertEqual(status.reason, "job data no longer exists in the guest")
        self.assertIn("no longer exists", status.output)

    async def test_prune_drops_old_finished_jobs_and_keeps_running_and_recent_ones(self) -> None:
        old = self.write_registry("job-old", started_at="2020-01-01T00:00:00Z")
        running = self.write_registry("job-run", started_at="2020-01-01T00:00:00Z")
        recent = self.write_registry("job-new", started_at="2099-01-01T00:00:00Z")
        self.guest.state_for[old.guest_dir] = "exited 0"
        self.guest.state_for[running.guest_dir] = "running"
        result = await self.service.prune(older_than_hours=24)
        self.assertEqual(result["removed"], ["job-old"])
        self.assertEqual(sorted(result["kept"]), ["job-new", "job-run"])
        self.assertFalse(self.registry_file("job-old").exists())
        self.assertTrue(self.registry_file(running.id).exists())
        self.assertTrue(self.registry_file(recent.id).exists())

    async def test_the_registry_details_are_echoed(self) -> None:
        status = await self.status("running")
        self.assertEqual((status.id, status.vm, status.command, status.started_at), ("job-aaaa1111", VM, "make", "2026-01-01T00:00:00Z"))

    async def test_the_state_script_gets_the_job_directory(self) -> None:
        await self.status("running")
        _, command, _ = self.guest.executed[0]
        self.assertEqual(command, ["sh", "-c", jobs._STATUS_POSIX, "pmcp-job", "/var/tmp/pmcp-jobs/job-aaaa1111"])

    async def test_unknown_job_ids_are_reported(self) -> None:
        with self.assertRaisesRegex(JobError, "No background job 'job-nope'"):
            await self.service.status("job-nope")

    async def test_job_ids_cannot_reach_outside_the_registry(self) -> None:
        (self.home / "secret.json").write_text(self.write_registry("job-decoy").model_dump_json(), encoding="utf-8")
        for evil in ("../secret", "..\\secret", "/etc/passwd", "job-aaaa1111/../../secret"):
            with self.subTest(job_id=evil):
                with self.assertRaises(JobError):
                    self.service.get(evil)

    async def test_admin_jobs_are_polled_as_admin(self) -> None:
        for ran_as, expected in (("root", True), ("SYSTEM", True), ("dev", False), (None, False)):
            with self.subTest(ran_as=ran_as):
                self.write_registry("job-bbbb2222", ran_as=ran_as)
                self.guest.executed.clear()
                await self.service.status("job-bbbb2222")
                self.assertTrue(all(kwargs["admin"] is expected for _, _, kwargs in self.guest.executed))
        self.write_registry("job-cccc3333", ran_as="dev")
        self.guest.executed.clear()
        await self.service.status("job-cccc3333", admin=True)
        self.assertTrue(all(kwargs["admin"] for _, _, kwargs in self.guest.executed))


class StatusOutputTests(JobTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.info = self.write_registry("job-dddd4444", ran_as="dev")
        self.guest.state = "running"

    async def status(self, **kwargs: Any):
        return await self.service.status(self.info.id, **kwargs)

    async def test_without_an_offset_the_tail_of_the_output_is_returned(self) -> None:
        self.guest.output = bytes(range(33, 123)) + bytes(range(33, 43))  # 100 printable bytes
        status = await self.status(max_bytes=30)
        self.assertEqual(status.output_size, 100)
        self.assertEqual(status.output_offset, 70)
        self.assertEqual(status.next_offset, 100)
        self.assertEqual(status.output.encode(), self.guest.output[70:])
        self.assertFalse(status.more)

    async def test_a_tail_starts_on_the_next_line_and_an_explicit_offset_does_not(self) -> None:
        self.guest.output = b"aaaa\nbbbb\ncccc\n"
        status = await self.status(max_bytes=8)
        self.assertEqual(status.output, "cccc\n")
        self.assertEqual(status.output_offset, 10)
        explicit = await self.status(offset=7, max_bytes=8)
        self.assertEqual(explicit.output_offset, 7)
        self.assertTrue(explicit.output.startswith("b"))

    async def test_short_output_is_returned_whole(self) -> None:
        self.guest.output = b"line one\nline two\n"
        status = await self.status()
        self.assertEqual(status.output, "line one\nline two\n")
        self.assertEqual((status.output_offset, status.next_offset, status.output_size, status.more), (0, 18, 18, False))

    async def test_an_explicit_offset_reads_forward_and_flags_more(self) -> None:
        self.guest.output = b"0123456789" * 10
        status = await self.status(offset=10, max_bytes=30)
        self.assertEqual(status.output, ("0123456789" * 3))
        self.assertEqual((status.output_offset, status.next_offset, status.output_size, status.more), (10, 40, 100, True))

    async def test_offset_zero_is_honoured_not_treated_as_missing(self) -> None:
        self.guest.output = b"A" * 50 + b"B" * 50
        status = await self.status(offset=0, max_bytes=20)
        self.assertEqual(status.output, "A" * 20)
        self.assertEqual(status.output_offset, 0)

    async def test_paging_with_next_offset_reassembles_the_whole_output(self) -> None:
        text = "".join(f"line {i:03d}\n" for i in range(40))
        self.guest.output = text.encode()
        collected, offset, pages = "", 0, 0
        while True:
            status = await self.status(offset=offset, max_bytes=64)
            collected += status.output
            offset, pages = status.next_offset, pages + 1
            if not status.more:
                break
            self.assertLess(pages, 50, "paging must make progress")
        self.assertEqual(collected, text)
        self.assertGreater(pages, 1)

    async def test_an_offset_at_or_past_the_end_returns_nothing_new(self) -> None:
        self.guest.output = b"x" * 40
        for offset in (40, 500):
            with self.subTest(offset=offset):
                status = await self.status(offset=offset)
                self.assertEqual((status.output, status.output_offset, status.next_offset, status.more, status.output_size), ("", offset, offset, False, 40))

    async def test_a_negative_offset_is_treated_as_zero(self) -> None:
        self.guest.output = b"abcdef"
        status = await self.status(offset=-10)
        self.assertEqual((status.output, status.output_offset), ("abcdef", 0))

    async def test_no_output_yet(self) -> None:
        self.guest.output = b""
        status = await self.status()
        self.assertEqual((status.output, status.output_offset, status.next_offset, status.output_size, status.more), ("", 0, 0, 0, False))

    async def test_a_missing_output_file_is_not_an_error(self) -> None:
        self.guest.out_missing = True
        self.guest.state = "exited 1"
        status = await self.status()
        self.assertEqual((status.state, status.exit_code, status.output, status.output_size), ("exited", 1, "", 0))

    async def test_the_output_file_lives_next_to_the_job_directory(self) -> None:
        self.guest.output = b"x"
        await self.status()
        read_commands = [command for _, command, _ in self.guest.executed if command[2] == files._READ_POSIX]
        self.assertTrue(read_commands)
        self.assertTrue(all(command[4] == "/var/tmp/pmcp-jobs/job-dddd4444/out" for command in read_commands))

    async def test_binary_output_is_not_dumped_into_the_reply(self) -> None:
        self.guest.output = b"\x89PNG\r\n\x1a\n" + bytes(range(256)) * 4
        status = await self.status()
        self.assertEqual(status.output, "[binary output omitted]")
        self.assertEqual(status.next_offset, len(self.guest.output), "the position still advances over binary data")

    async def test_a_tail_that_starts_inside_a_multibyte_character_is_still_text(self) -> None:
        # Fixed: the default tail offset and every page boundary are byte positions that often fall inside a UTF-8
        # character; such chunks used to be reported as "[binary output omitted]".
        self.guest.output = ("\u00e9" * 40).encode("utf-8")  # 80 bytes, every character 2 bytes wide
        status = await self.status(max_bytes=31)  # tail starts at byte 49: the middle of a character
        self.assertNotEqual(status.output, "[binary output omitted]")
        self.assertEqual(status.output.count("\u00e9"), 15)
        self.assertEqual((status.output_offset, status.next_offset, status.more), (49, 80, False))

    async def test_a_page_that_ends_inside_a_character_is_still_text(self) -> None:
        self.guest.output = ("\u2713 ok\n" * 20).encode("utf-8")  # the check mark is 3 bytes
        status = await self.status(offset=0, max_bytes=100)
        self.assertNotEqual(status.output, "[binary output omitted]")
        self.assertIn("\u2713 ok", status.output)

    async def test_paging_through_multibyte_text_never_calls_it_binary(self) -> None:
        text = "\u00e9" * 100
        self.guest.output = text.encode("utf-8")
        collected, offset = "", 0
        while True:
            status = await self.status(offset=offset, max_bytes=51)  # odd, so most boundaries split a character
            self.assertNotEqual(status.output, "[binary output omitted]")
            # A character cut by the page boundary is left for the next page.
            self.assertIn(status.next_offset - offset, (50, 51))
            collected += status.output
            offset = status.next_offset
            if not status.more:
                break
        self.assertEqual(offset, 200, "every byte was covered")
        self.assertEqual(collected, text, "no character is damaged by a page boundary")

    async def test_a_few_undecodable_bytes_do_not_turn_text_into_binary(self) -> None:
        self.guest.output = b"a" * 92 + b"\xff" * 8
        status = await self.status()
        self.assertTrue(status.output.startswith("a" * 92))
        self.assertEqual(len(status.output), 100)

    async def test_mostly_undecodable_data_is_binary(self) -> None:
        self.guest.output = b"a" * 88 + b"\xff" * 12
        self.assertEqual((await self.status()).output, "[binary output omitted]")

    async def test_control_characters_count_against_text(self) -> None:
        self.guest.output = b"a" * 84 + b"\x00" * 15 + b"\xff"
        self.assertEqual((await self.status()).output, "[binary output omitted]")
        self.guest.output = b"a" * 92 + b"\x00" * 7 + b"\xff"
        self.assertNotEqual((await self.status()).output, "[binary output omitted]")

    async def test_tabs_and_newlines_are_text(self) -> None:
        self.guest.output = ("col1\tcol2\r\nrow\t2\n" * 10).encode() + b"\xff"
        status = await self.status()
        self.assertIn("col1\tcol2\r\nrow\t2\n", status.output)

    async def test_utf8_text_is_returned_as_text_when_the_boundaries_are_clean(self) -> None:
        self.guest.output = ("\u2713 passed\n" * 5).encode("utf-8")
        status = await self.status()
        self.assertEqual(status.output, "\u2713 passed\n" * 5)


class StatusWindowsTests(WindowsJobTestCase):
    async def state_script(self) -> str:
        info = self.windows_job("job-1a1a1a1a")
        await self.service.status(info.id)
        return self.guest.shells[0][1]

    async def test_the_guests_answer_is_parsed_whatever_the_line_endings(self) -> None:
        info = self.windows_job()
        for answer, state, code in (
            ("running\r\n", "running", None),
            ("exited 0\r\n", "exited", 0),
            ("exited 143\r\n", "exited", 143),
            ("exited \r\n", "exited", None),  # the exit file was still being written
            ("unknown\r\n", "unknown", None),
            ("", "unknown", None),
        ):
            with self.subTest(answer=answer):
                self.guest.state = answer
                status = await self.service.status(info.id)
                self.assertEqual((status.state, status.exit_code), (state, code))

    async def test_running_needs_the_recorded_pid_to_have_the_recorded_creation_time(self) -> None:
        # Fixed: "running" only meant that some process had the recorded pid, which after a guest reboot can be anything.
        script = await self.state_script()
        self.assertIn(jobs._PS_ALIVE, script)
        self.assertIn("$want = Get-JobFile 'started'", script)
        self.assertIn("return ((Get-JobStartTicks (Get-JobFile 'pid')) -eq $want)", script)
        self.assertIn(".StartTime.ToUniversalTime().Ticks", script)
        # A job whose creation time was never recorded cannot be checked, so it is not "running".
        self.assertIn("if ($want.Length -eq 0) { return $false }", script)
        # Neither can one whose files or process cannot be read: those answer '' instead of throwing.
        self.assertEqual(script.count("catch { return '' }"), 2)

    async def test_an_exit_file_wins_over_the_process_check(self) -> None:
        script = await self.state_script()
        self.assertInOrder(
            script,
            "if (Test-Path -LiteralPath (Join-Path $d 'exit')) { 'exited ' + (Get-JobFile 'exit') }",
            "elseif (Test-JobAlive) { 'running' }",
            "else { 'unknown' }",
        )

    async def test_polling_never_changes_the_guest(self) -> None:
        script = await self.state_script()
        for verb in ("taskkill", "Stop-Process", "Start-Process", "Set-Content", "Out-File", "New-Item", "Remove-Item"):
            self.assertNotIn(verb, script)

    async def test_a_job_recorded_in_the_previous_windows_folder_is_still_polled_there(self) -> None:
        directory = rf"{OLD_WIN_JOBS}\job-legacywin"
        info = self.write_registry("job-legacywin", ran_as="SYSTEM", guest_dir=directory)
        await self.service.status(info.id)
        self.assertIn(f"$d = '{directory}'", self.guest.shells[0][1])

    async def test_the_job_directory_is_quoted_for_powershell(self) -> None:
        info = self.write_registry("job-2b2b2b2b", ran_as="SYSTEM", guest_dir=r"C:\Users\O'Brien\jobs\job-2b2b2b2b")
        await self.service.status(info.id)
        self.assertTrue(self.guest.shells[0][1].startswith(r"$d = 'C:\Users\O''Brien\jobs\job-2b2b2b2b'; "))

    async def test_windows_state_and_output(self) -> None:
        info = self.write_registry("job-eeee5555", ran_as="SYSTEM")
        info_dir = rf"C:\ProgramData\ParallelsProMCP\jobs\{info.id}"
        self.registry_file(info.id).write_text(info.model_copy(update={"guest_dir": info_dir}).model_dump_json(), encoding="utf-8")
        self.guest.state = "exited 3"
        self.guest.output = b"build failed\r\n"
        status = await self.service.status(info.id)
        self.assertEqual((status.state, status.exit_code), ("exited", 3))
        self.assertEqual(status.output, "build failed\r\n")
        self.assertEqual(self.guest.executed, [])
        state_script = self.guest.shells[0][1]
        self.assertIn(f"$d = '{info_dir}'", state_script)
        read_script = self.guest.shells[1][1]
        self.assertIn(rf"'{info_dir}\out'", read_script)
        self.assertTrue(all(kwargs["admin"] for _, _, kwargs in self.guest.shells), "SYSTEM jobs are polled as admin")


# ================================================================================================
# stop
# ================================================================================================


class StopTests(JobTestCase):
    async def test_a_plain_stop_sends_term(self) -> None:
        info = self.write_registry("job-ffff6666", ran_as="dev")
        result = await self.service.stop(info.id)
        self.assertEqual(result, {"id": info.id, "result": "stopped"})
        _, command, kwargs = self.guest.executed[0]
        self.assertEqual(command, ["sh", "-c", jobs._STOP_POSIX, "pmcp-job", info.guest_dir, "TERM"])
        self.assertFalse(kwargs["admin"])

    async def test_force_sends_kill(self) -> None:
        info = self.write_registry("job-ffff6666", ran_as="dev")
        await self.service.stop(info.id, force=True)
        self.assertEqual(self.guest.executed[0][1][-1], "KILL")

    async def test_jobs_started_as_root_are_stopped_as_root(self) -> None:
        for ran_as, expected in (("root", True), ("dev", False), (None, False)):
            with self.subTest(ran_as=ran_as):
                self.write_registry("job-1111aaaa", ran_as=ran_as)
                self.guest.executed.clear()
                await self.service.stop("job-1111aaaa")
                self.assertIs(self.guest.executed[0][2]["admin"], expected)

    async def test_the_guests_verdict_is_passed_on(self) -> None:
        self.write_registry("job-2222bbbb")
        self.guest.stop_reply = reply("running")
        self.assertEqual((await self.service.stop("job-2222bbbb"))["result"], "running")
        self.guest.stop_reply = reply("")
        self.assertEqual((await self.service.stop("job-2222bbbb"))["result"], "stopped", "an empty answer means it is gone")

    async def test_failures_are_reported(self) -> None:
        self.write_registry("job-3333cccc")
        self.guest.stop_reply = reply(stderr="no such job", returncode=2)
        with self.assertRaisesRegex(JobError, "no such job"):
            await self.service.stop("job-3333cccc")
        self.guest.stop_reply = reply(returncode=2)
        with self.assertRaisesRegex(JobError, "could not stop the job"):
            await self.service.stop("job-3333cccc")

    async def test_unknown_jobs_are_reported(self) -> None:
        with self.assertRaisesRegex(JobError, "No background job"):
            await self.service.stop("job-missing")
        self.assertEqual(self.guest.executed, [])


def taskkills(script: str) -> list[str]:
    """The arguments of every taskkill.exe call in a Windows script, in order."""
    return [args.strip() for args in re.findall(r"taskkill\.exe ([^;|]*)", script)]


class StopWindowsTests(WindowsJobTestCase):
    async def stop_script(self, *, force: bool = False) -> str:
        info = self.windows_job()
        self.guest.shells.clear()
        await self.service.stop(info.id, force=force)
        return self.guest.shells[0][1]

    async def test_windows_jobs_are_killed_with_taskkill_as_admin(self) -> None:
        info = self.windows_job("job-4444dddd", ran_as="dev")
        result = await self.service.stop(info.id)
        self.assertEqual(result["result"], "stopped")
        _, script, kwargs = self.guest.shells[0]
        self.assertTrue(kwargs["admin"])
        self.assertIn(f"$d = '{info.guest_dir}'", script)
        self.assertIn("taskkill.exe /PID $id /T /F", script)

    async def test_without_force_the_process_tree_is_asked_to_close_before_it_is_killed(self) -> None:
        # Fixed: force was ignored on Windows; stop always ran "taskkill /T /F", so nothing ever got to shut down.
        script = await self.stop_script()
        self.assertEqual(taskkills(script), ["/PID $id /T", "/PID $id /T /F"])
        # Ask, wait up to 3 seconds, and only if it is still there insist; then wait for it to die.
        self.assertInOrder(
            script,
            "taskkill.exe /PID $id /T | Out-Null; Wait-JobGone 3; if (Test-JobAlive) { ",
            "taskkill.exe /PID $id /T /F | Out-Null; Wait-JobGone 2; }",
        )

    async def test_the_grace_period_ends_as_soon_as_the_process_is_gone(self) -> None:
        script = await self.stop_script()
        self.assertIn("$until = (Get-Date).AddSeconds($sec)", script)
        self.assertIn("while ((Test-JobAlive) -and ((Get-Date) -lt $until)) { Start-Sleep -Milliseconds 100 }", script)

    async def test_force_kills_at_once(self) -> None:
        script = await self.stop_script(force=True)
        self.assertEqual(taskkills(script), ["/PID $id /T /F"])
        self.assertNotIn("Wait-JobGone 3", script, "no grace period")
        self.assertIn("taskkill.exe /PID $id /T /F | Out-Null; Wait-JobGone 2;", script, "it still waits for the process to die before reporting")

    async def test_force_changes_what_is_sent(self) -> None:
        self.assertNotEqual(await self.stop_script(force=False), await self.stop_script(force=True))

    async def test_only_a_process_that_is_verifiably_the_job_is_ever_killed(self) -> None:
        # Fixed: the pid file was trusted, so after a reboot an unrelated process with the recycled pid was killed.
        for force in (False, True):
            with self.subTest(force=force):
                script = await self.stop_script(force=force)
                self.assertIn(jobs._PS_ALIVE, script, "the same pid-and-creation-time check as status")
                # "not running" is decided on pid AND creation time before the first taskkill ...
                self.assertInOrder(script, "$id = Get-JobFile 'pid'", "elseif (-not (Test-JobAlive)) { 'not running' }", "taskkill.exe")
                # ... and the forced kill that follows a polite one is decided again first.
                if not force:
                    self.assertIn("Wait-JobGone 3; if (Test-JobAlive) { taskkill.exe /PID $id /T /F", script)
                # A job with no recorded creation time cannot be told from a recycled pid, so it is left alone.
                self.assertIn("if ($want.Length -eq 0) { return $false }", script)

    async def test_an_exited_job_is_reported_before_anything_else_is_looked_at(self) -> None:
        for force in (False, True):
            with self.subTest(force=force):
                script = await self.stop_script(force=force)
                self.assertInOrder(
                    script,
                    "$id = Get-JobFile 'pid'",
                    "'no such job'",
                    "elseif (Test-Path -LiteralPath (Join-Path $d 'exit')) { 'already exited (' + (Get-JobFile 'exit') + ')' }",
                    "elseif (-not (Test-JobAlive)) { 'not running' }",
                    "taskkill.exe",
                )

    async def test_143_is_written_only_when_the_job_is_gone_and_wrote_no_exit_file_itself(self) -> None:
        for force in (False, True):
            with self.subTest(force=force):
                script = await self.stop_script(force=force)
                self.assertEqual(script.count("-Value 143"), 1)
                self.assertIn(
                    "if (Test-JobAlive) { 'running' } else { if (-not (Test-Path -LiteralPath (Join-Path $d 'exit'))) "
                    "{ Set-Content -LiteralPath (Join-Path $d 'exit') -Value 143 }; 'stopped' }",
                    script,
                )
                self.assertGreater(script.index("-Value 143"), script.rindex("taskkill.exe"))

    async def test_the_guests_verdict_is_passed_on(self) -> None:
        info = self.windows_job()
        for answer, expected in (
            ("stopped", "stopped"),
            ("running", "running"),
            ("not running", "not running"),
            ("already exited (0)", "already exited (0)"),
            ("already exited (143)", "already exited (143)"),
            ("", "stopped"),  # an empty answer means it is gone
        ):
            for ending in ("", "\r\n"):
                with self.subTest(answer=answer, crlf=bool(ending)):
                    self.guest.stop_reply = reply(answer + ending)
                    self.assertEqual(await self.service.stop(info.id), {"id": info.id, "result": expected})

    async def test_a_job_without_a_pid_file_is_an_error_like_on_posix(self) -> None:
        info = self.windows_job()
        self.guest.stop_reply = reply(stderr="no such job", returncode=2)
        with self.assertRaisesRegex(JobError, "no such job"):
            await self.service.stop(info.id)
        self.guest.stop_reply = reply(returncode=2)
        with self.assertRaisesRegex(JobError, "could not stop the job"):
            await self.service.stop(info.id)

    async def test_a_missing_or_garbled_pid_file_is_reported_on_stderr_with_exit_code_2(self) -> None:
        for force in (False, True):
            with self.subTest(force=force):
                script = await self.stop_script(force=force)
                self.assertInOrder(
                    script,
                    "$id = Get-JobFile 'pid'",
                    "if ($id -notmatch '^[0-9]+$') { [Console]::Error.WriteLine('no such job'); exit 2 }",
                )

    async def test_the_job_directory_is_quoted_for_powershell(self) -> None:
        for directory in (r"C:\Users\O'Brien\jobs\job-3c3c3c3c", "C:\\Users\\dev\u2019s\\jobs\\job-3c3c3c3c"):
            for force in (False, True):
                with self.subTest(directory=directory, force=force):
                    info = self.write_registry("job-3c3c3c3c", ran_as="SYSTEM", guest_dir=directory)
                    self.guest.shells.clear()
                    await self.service.stop(info.id, force=force)
                    script = self.guest.shells[0][1]
                    self.assertTrue(script.startswith(f"$d = {ps_quote(directory)}; "))
                    self.assertEqual(powershell_problems(script), [])
        self.assertEqual(ps_quote(r"C:\Users\O'Brien"), r"'C:\Users\O''Brien'")


# ================================================================================================
# the Windows scripts as a whole (there is no Windows machine in the test loop, so check their shape)
# ================================================================================================


class WindowsScriptShapeTests(WindowsJobTestCase):
    async def test_every_script_is_one_line_of_windows_powershell_5_1(self) -> None:
        scripts = await self.sent_scripts()
        self.assertEqual(sorted(scripts), ["force stop", "start", "status", "stop"])
        for label, script in scripts.items():
            with self.subTest(script=label):
                self.assertEqual(powershell_problems(script), [])

    async def test_the_creation_time_is_computed_by_the_same_code_when_it_is_recorded_and_when_it_is_checked(self) -> None:
        for label, script in (await self.sent_scripts()).items():
            with self.subTest(script=label):
                self.assertIn(jobs._PS_START_TICKS, script)

    async def test_every_script_that_uses_a_helper_defines_it(self) -> None:
        # Each script is a self-contained one-liner: a function that is called but not defined fails only in the guest.
        for label, script in (await self.sent_scripts()).items():
            with self.subTest(script=label):
                defined = set(re.findall(r"function ([A-Za-z]+-[A-Za-z]+)", script))
                called = set(re.findall(r"\b(?:Get-Job[A-Za-z]*|Test-JobAlive|Wait-JobGone)\b", ps_literals_removed(script)))
                self.assertEqual(called - defined, set())


class PowerShellLintTests(unittest.TestCase):
    """powershell_problems() has to find what it claims to, or the checks above prove nothing."""

    def test_it_accepts_ordinary_one_line_powershell(self) -> None:
        for script in (
            "$a = 1; if ($a -eq 1) { 'x' } else { 'y' }",
            "$s = 'it''s ) { [ not code'; [int]($s.Length)",  # brackets inside a literal do not count
            "function F($x) { try { return [string]$x } catch { return '' } }; F 1",
            "$a -eq $pidText; $b = $pid",  # reading $pid is fine; assigning to it is not
        ):
            with self.subTest(script=script):
                self.assertEqual(powershell_problems(script), [])

    def test_it_catches_what_it_claims_to(self) -> None:
        for script, expected in (
            ("$a = 1\n$b = 2", "one line"),
            ('$a = "x"', "double quote"),
            ("$a = 'x", "not closed"),
            ("if ($a) { 'x' ", "unclosed"),
            ("$a) + (", "unbalanced"),
            ("if ($a) { 'x' ]", "unbalanced"),
            ("$a ?? 1", "??"),
            ("$a -and $b || $c", "||"),
            ("a && b", "&&"),
            ("$a?.b", "?."),
            ("$x ? 1 : 2", "ternary"),
            ("1..3 | ForEach-Object -Parallel { $_ }", "-Parallel"),
            ("$pid = 5", "automatic variable"),
            ("$Input = 5", "automatic variable"),
        ):
            with self.subTest(script=script):
                problems = powershell_problems(script)
                self.assertTrue(any(expected in problem for problem in problems), problems)


@unittest.skipUnless(shutil.which("pwsh"), "needs PowerShell (pwsh) on the host")
class WindowsScriptsParseTests(WindowsJobTestCase):
    """Let PowerShell itself parse the scripts.

    pwsh is PowerShell 7: its parser accepts everything Windows PowerShell 5.1 does, and more, so this catches
    syntax errors but not 7-only syntax (powershell_problems() looks for that).
    """

    def parse_error(self, script: str) -> str | None:
        done = subprocess.run(
            ["pwsh", "-NoProfile", "-NonInteractive", "-Command", "$ErrorActionPreference = 'Stop'; [void][scriptblock]::Create($env:PMCP_SCRIPT)"],
            env={**os.environ, "PMCP_SCRIPT": script},
            capture_output=True,
            text=True,
            timeout=60,
        )
        return None if done.returncode == 0 else (done.stderr or done.stdout).strip() or "pwsh failed"

    def test_the_parser_notices_a_syntax_error(self) -> None:
        self.assertIsNone(self.parse_error("if ($a) { 'x' }"))
        self.assertIsNotNone(self.parse_error("if ($a { 'x' }"))

    async def test_every_script_and_the_job_runner_parse(self) -> None:
        scripts = await self.sent_scripts()
        scripts["job runner"] = self.encoded_runner(scripts["start"])
        for label, script in scripts.items():
            with self.subTest(script=label):
                self.assertIsNone(await asyncio.to_thread(self.parse_error, script))  # pwsh is slow to start: not on the loop


# ================================================================================================
# registry
# ================================================================================================


class RegistryTests(JobTestCase):
    async def test_get_returns_the_stored_job(self) -> None:
        stored = self.write_registry("job-5555eeee", ran_as="dev", pid=9)
        self.assertEqual(self.service.get("job-5555eeee"), stored)

    async def test_jobs_survive_a_new_service_instance(self) -> None:
        info = await self.started("make")
        fresh = JobService(self.guest, GuestFileService(self.guest))  # type: ignore[arg-type]
        self.assertEqual(fresh.get(info.id), info)
        self.assertEqual([j.id for j in fresh.list()], [info.id])

    async def test_list_filters_by_vm(self) -> None:
        self.write_registry("job-0000aaaa", uuid=UUID)
        self.write_registry("job-0000bbbb", uuid=OTHER_UUID)
        self.write_registry("job-0000cccc", uuid=UUID)
        self.assertEqual({j.id for j in self.service.list()}, {"job-0000aaaa", "job-0000bbbb", "job-0000cccc"})
        self.assertEqual({j.id for j in self.service.list(UUID)}, {"job-0000aaaa", "job-0000cccc"})
        self.assertEqual(self.service.list("33333333-3333-3333-3333-333333333333"), [])

    async def test_corrupt_registry_files_are_skipped(self) -> None:
        self.write_registry("job-1234abcd")
        (jobs_dir() / "job-broken.json").write_text("{not json", encoding="utf-8")
        (jobs_dir() / "job-wrong.json").write_text('{"id": 3}', encoding="utf-8")
        (jobs_dir() / "notes.txt").write_text("ignored", encoding="utf-8")
        self.assertEqual([j.id for j in self.service.list()], ["job-1234abcd"])

    async def test_list_returns_at_most_one_hundred_jobs(self) -> None:
        for i in range(120):
            self.write_registry(f"job-{i:08x}", started_at=f"2026-01-01T00:{i // 60:02d}:{i % 60:02d}Z")
        self.assertEqual(len(self.service.list()), 100)

    async def test_list_is_chronological_and_keeps_the_newest_one_hundred(self) -> None:
        # Fixed: the registry files were sorted by (random) id, so "newest last" did not hold and jobs[-100:] could
        # drop the newest job once there were more than 100.
        for i in range(101):
            self.write_registry(f"job-ffff{100 - i:04x}", started_at=f"2026-01-01T{i // 3600:02d}:{(i // 60) % 60:02d}:{i % 60:02d}Z")
        self.write_registry("job-00000000", started_at="2026-06-01T00:00:00Z")  # the newest, with the smallest id
        listed = self.service.list()
        self.assertEqual(len(listed), 100)
        self.assertEqual(listed[-1].id, "job-00000000")
        stamps = [j.started_at for j in listed]
        self.assertEqual(stamps, sorted(stamps))
        self.assertNotIn("job-ffff0064", [j.id for j in listed], "the oldest job is the one that falls off")

    async def test_list_orders_by_start_time_not_by_id(self) -> None:
        self.write_registry("job-aaaaaaaa", started_at="2026-03-03T00:00:00Z")
        self.write_registry("job-bbbbbbbb", started_at="2026-01-01T00:00:00Z")
        self.write_registry("job-cccccccc", started_at="2026-02-02T00:00:00Z")
        self.assertEqual([j.id for j in self.service.list()], ["job-bbbbbbbb", "job-cccccccc", "job-aaaaaaaa"])

    async def test_the_vm_filter_keeps_the_chronological_order(self) -> None:
        self.write_registry("job-0000aaaa", uuid=UUID, started_at="2026-05-05T00:00:00Z")
        self.write_registry("job-0000bbbb", uuid=OTHER_UUID, started_at="2026-01-01T00:00:00Z")
        self.write_registry("job-0000cccc", uuid=UUID, started_at="2026-02-02T00:00:00Z")
        self.assertEqual([j.id for j in self.service.list(UUID)], ["job-0000cccc", "job-0000aaaa"])

    async def test_jobs_json_is_json_safe(self) -> None:
        info = await self.started("make")
        data = jobs_json([info])
        self.assertEqual(data[0]["id"], info.id)
        json.dumps(data)


if __name__ == "__main__":
    unittest.main()


@unittest.skipUnless(sys.platform != "win32" and shutil.which("pgrep"), "needs a POSIX host with pgrep")
class RealShellJobScriptTests(unittest.TestCase):
    """Run the real job scripts under every POSIX shell on this machine.

    Guests use whatever /bin/sh they have (dash on Debian/Ubuntu, bash on macOS), and the shells disagree
    on details such as "kill -SIG -- -PGID", so the scripts are exercised for real, with local sleeps only.
    """

    SHELLS = [s for s in ("/bin/sh", "/bin/dash", "/bin/bash", "/bin/zsh", "/bin/ksh") if os.path.exists(s)]

    def _report_missing_zsh(self) -> None:
        # Show the zsh cases as skipped instead of letting them vanish.
        with self.subTest(shell="/bin/zsh"):
            self.skipTest("/bin/zsh is not installed on this host")

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="pmcp-jobs-real-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def run_script(self, shell: str, script: str, *args: str) -> str:
        done = subprocess.run([shell, "-c", script, "pmcp-job", *args], capture_output=True, text=True, timeout=20)
        return done.stdout.strip()

    def survivors(self, marker: str) -> list[str]:
        return subprocess.run(["pgrep", "-f", marker], capture_output=True, text=True).stdout.split()

    def test_stop_ends_the_job_and_everything_it_started(self) -> None:


        for index, shell in enumerate(self.SHELLS):
            with self.subTest(shell=shell):
                marker = f"sleep 46{index}[01]"
                job = self.tmp / f"job-{index}"
                self.run_script(shell, jobs._START_POSIX, str(job), f"sleep 46{index}0 & sleep 46{index}1; echo never")
                deadline = time.monotonic() + 5
                while len(self.survivors(marker)) < 2 and time.monotonic() < deadline:
                    time.sleep(0.05)
                try:
                    self.assertEqual(self.run_script(shell, jobs._STATUS_POSIX, str(job)), "running")
                    self.assertEqual(self.run_script(shell, jobs._STOP_POSIX, str(job), "TERM"), "stopped")
                    time.sleep(0.3)
                    self.assertEqual(self.survivors(marker), [], "the job's children must not outlive it")
                    self.assertEqual(self.run_script(shell, jobs._STATUS_POSIX, str(job)), "exited 143")
                    self.assertEqual(self.run_script(shell, jobs._STOP_POSIX, str(job), "TERM"), "already exited (143)")
                finally:
                    for pid in self.survivors(marker):
                        subprocess.run(["kill", "-9", pid], capture_output=True)

    def test_a_finished_job_reports_its_exit_code(self) -> None:


        for index, shell in enumerate(self.SHELLS):
            with self.subTest(shell=shell):
                job = self.tmp / f"done-{index}"
                self.run_script(shell, jobs._START_POSIX, str(job), "echo hi; exit 3")
                deadline = time.monotonic() + 5
                while not (job / "exit").exists() and time.monotonic() < deadline:
                    time.sleep(0.05)
                self.assertEqual(self.run_script(shell, jobs._STATUS_POSIX, str(job)), "exited 3")
                self.assertEqual((job / "out").read_text(), "hi\n")

    def test_fast_output_over_8kb_keeps_the_marker_and_the_folder(self) -> None:
        body = "i=0; while [ \"$i\" -lt 9000 ]; do printf A; i=$((i + 1)); done"
        # zsh -s -c keeps the command name in $1 (SHINSTDIN). bash -s -c does not.
        # stdin is /dev/null so -s cannot block on a terminal.
        launches = [(shell, [shell, "-c"]) for shell in self.SHELLS]
        if os.path.exists("/bin/zsh"):
            launches.append(("/bin/zsh -s", ["/bin/zsh", "-s", "-c"]))
        else:
            self._report_missing_zsh()
        for index, (label, argv) in enumerate(launches):
            with self.subTest(shell=label):
                job = self.tmp / f"big-{index}"
                done = subprocess.run(
                    [*argv, jobs._START_POSIX, "pmcp-job", str(job), body, "25"],
                    capture_output=True, text=True, timeout=20, stdin=subprocess.DEVNULL,
                )
                self.assertEqual(done.returncode, 0, done.stderr)
                parsed = jobs._parse_inline(done.stdout)
                self.assertIsNotNone(parsed, done.stdout[-200:])
                output, code, truncated = parsed
                self.assertEqual((code, truncated, len(output)), (0, True, 7000))
                self.assertTrue(set(output) <= {"A"})
                self.assertGreater(done.stdout.find("PMCP_INLINE"), 1000)
                self.assertIn("PMCP_END", done.stdout)
                self.assertTrue((job / "out").is_file())
                self.assertTrue((job / "exit").is_file())
                pid = (job / "pid").read_text().strip()
                self.assertRegex(pid, r"^[0-9]+$")
                self.assertNotIn("PMCP_INLINE", pid)

    def test_without_a_poll_count_the_start_script_prints_only_the_pid(self) -> None:
        launches = [(shell, [shell, "-c"]) for shell in self.SHELLS]
        if os.path.exists("/bin/zsh"):
            launches.append(("/bin/zsh -s", ["/bin/zsh", "-s", "-c"]))
        else:
            self._report_missing_zsh()
        for index, (label, argv) in enumerate(launches):
            with self.subTest(shell=label):
                job = self.tmp / f"nopoll-{index}"
                done = subprocess.run(
                    [*argv, jobs._START_POSIX, "pmcp-job", str(job), "echo hi"],
                    capture_output=True, text=True, timeout=20, stdin=subprocess.DEVNULL,
                )
                self.assertEqual(done.returncode, 0, done.stderr)
                self.assertNotIn("PMCP_INLINE", done.stdout)
                pid = done.stdout.strip()
                self.assertRegex(pid, r"^[0-9]+$")
                self.assertEqual((job / "pid").read_text().strip(), pid)
                deadline = time.monotonic() + 5
                while not (job / "exit").is_file() and time.monotonic() < deadline:
                    time.sleep(0.05)
                self.assertTrue((job / "exit").is_file(), done.stderr)

    def test_a_relative_directory_named_pmcp_job_stays_the_job_directory(self) -> None:
        # $1 equal to the command name is the directory when the shell put the
        # name in $0. Run from a temp cwd so the path stays the relative string.
        body = "echo hi"
        launches = [(shell, [shell, "-c"]) for shell in ("/bin/sh", "/bin/dash", "/bin/bash") if os.path.exists(shell)]
        if os.path.exists("/bin/zsh"):
            launches.append(("/bin/zsh -c", ["/bin/zsh", "-c"]))
            launches.append(("/bin/zsh -s", ["/bin/zsh", "-s", "-c"]))
        else:
            self._report_missing_zsh()
        self.assertTrue(launches)
        for index, (label, argv) in enumerate(launches):
            with self.subTest(shell=label):
                work = self.tmp / f"rel-{index}"
                work.mkdir()
                done = subprocess.run(
                    [*argv, jobs._START_POSIX, "pmcp-job", "pmcp-job", body, "25"],
                    capture_output=True,
                    text=True,
                    timeout=20,
                    stdin=subprocess.DEVNULL,
                    cwd=work,
                )
                self.assertEqual(done.returncode, 0, done.stderr)
                job = work / "pmcp-job"
                self.assertEqual((job / "script").read_text(), body)
                self.assertEqual((job / "out").read_text(), "hi\n")
                self.assertEqual((job / "exit").read_text().strip(), "0")
                parsed = jobs._parse_inline(done.stdout)
                self.assertIsNotNone(parsed, done.stdout[-200:])
                output, code, truncated = parsed
                self.assertEqual((output, code, truncated), ("hi\n", 0, False))
                self.assertFalse((work / body).exists())

    def test_exported_zsh_version_does_not_print_a_setopt_error(self) -> None:
        shells = []
        for shell in ("/bin/sh", "/bin/dash", "/bin/bash"):
            if not os.path.exists(shell):
                continue
            probe_env = {key: value for key, value in os.environ.items() if key not in {"ZSH_VERSION", "ZSH_NAME"}}
            probe = subprocess.run(
                [shell, "-c", 'printf %s "${ZSH_VERSION-}"'],
                capture_output=True,
                text=True,
                timeout=10,
                env=probe_env,
            )
            if probe.returncode == 0 and probe.stdout == "":
                shells.append(shell)
        self.assertTrue(shells, "needs a non-zsh shell")
        for index, shell in enumerate(shells):
            with self.subTest(shell=shell):
                job = self.tmp / f"zshver-{index}"
                env = os.environ.copy()
                env["ZSH_VERSION"] = "5.9"
                env.pop("ZSH_NAME", None)
                done = subprocess.run(
                    [shell, "-c", jobs._START_POSIX, "pmcp-job", str(job), "echo hi", "25"],
                    capture_output=True,
                    text=True,
                    timeout=20,
                    stdin=subprocess.DEVNULL,
                    env=env,
                )
                self.assertEqual(done.returncode, 0, done.stderr)
                # The outer shell must not report setopt. The detached login
                # shell inherits ZSH_VERSION, so its own startup files may write
                # to the job output. That text is not the start script's stderr.
                self.assertEqual(done.stderr, "")
                self.assertNotIn("setopt", done.stderr)
                self.assertIn("hi\n", (job / "out").read_text())
                self.assertEqual((job / "exit").read_text().strip(), "0")
                parsed = jobs._parse_inline(done.stdout)
                self.assertIsNotNone(parsed, done.stdout[-200:])
                self.assertEqual(parsed[1], 0)
                self.assertIn("hi\n", parsed[0])

    def test_a_recycled_pid_is_not_mistaken_for_the_job(self) -> None:


        job = self.tmp / "recycled"
        job.mkdir()
        (job / "pid").write_text(str(os.getpid()))  # alive, but not this job
        for shell in self.SHELLS:
            with self.subTest(shell=shell):
                self.assertEqual(self.run_script(shell, jobs._STATUS_POSIX, str(job)), "unknown")
                self.assertEqual(self.run_script(shell, jobs._STOP_POSIX, str(job), "TERM"), "not running")

    def test_a_missing_job_directory_prints_missing(self) -> None:
        for shell in self.SHELLS:
            with self.subTest(shell=shell):
                self.assertEqual(self.run_script(shell, jobs._STATUS_POSIX, str(self.tmp / "gone")), "missing")
