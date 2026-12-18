"""vm_run after snapshot_revert, isolation, and the apt lock hint."""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import tempfile
import time
from types import SimpleNamespace
from typing import Any
import unittest
from unittest import mock

os.environ.setdefault("PARALLELS_MCP_NO_ELICIT", "1")

from parallels_mcp.gate import AuditSpan, Target
from parallels_mcp.guest import (
    APT_LOCK_HINT,
    ISOLATE_ON_NOTE,
    ISOLATED_MESSAGE,
    ISOLATION_UNVERIFIED_MESSAGE,
    ISOLATION_REAPPLY_FAILED_NOTE,
    REVERT_ISOLATED_NOTE,
    REVERT_NOTE,
    SESSION_REPAIRED_NOTE,
    GuestService,
    GuestSession,
    GuestSessionError,
    apt_lock_hint,
    isolation_setting,
    parallels_refused_guest_exec,
    session_refused,
)
from parallels_mcp.audit import ActivityLog
from parallels_mcp.manage import configure_vm
from parallels_mcp.policy import MAC
from parallels_mcp.prl import CommandResult
from parallels_mcp.snapshots import SnapshotOperationResult
from parallels_mcp.vm import VmService

UUID = "11111111-1111-1111-1111-111111111111"
REFUSED = (
    "Unable to open new session in this virtual machine. Make sure your virtual machine has finished booting, "
    "runs the latest version of Parallels Tools, and is not isolated from the host OS."
)


_HOMES: list[str] = []


def tearDownModule() -> None:
    for home in _HOMES:
        shutil.rmtree(home, ignore_errors=True)


def _home(isolated: int | None) -> str:
    home = tempfile.mkdtemp(prefix="vmb-iso-")
    _HOMES.append(home)
    if isolated is not None:
        Path(home, "config.pvs").write_text(
            f"<ParallelsVirtualMachine><Settings><IsolatedVm>{isolated}</IsolatedVm></Settings></ParallelsVirtualMachine>",
            encoding="utf-8",
        )
    return home


class Discovery:
    def __init__(self, home: str | None, *, tools: str = "installed") -> None:
        self.home = home
        self.tools = tools

    async def __call__(self, *args: str, timeout: float) -> list[dict[str, Any]]:
        row: dict[str, Any] = {"uuid": UUID, "name": "Ubuntu", "status": "running", "OS": "ubuntu", "GuestTools": {"state": self.tools}}
        if self.home:
            row["Home"] = self.home
        if args[:3] in {("list", "-a", "-j"), ("list", "-i", "-j")}:
            return [row]
        raise AssertionError(args)


class Guest:
    """A prlctl runner whose exec is refused until isolation is set off ``fix_after`` times."""

    def __init__(
        self,
        *,
        refuse_until_fixed: bool = True,
        never_fixed: bool = False,
        set_fails: bool = False,
        on_set=None,
    ) -> None:
        self.calls: list[tuple[str, ...]] = []
        self.fixed = not refuse_until_fixed
        self.never_fixed = never_fixed
        self.set_fails = set_fails
        self.on_set = on_set
        self.set_timeouts: list[float] = []

    async def __call__(self, *args: str, timeout: float, stdin=None) -> CommandResult:
        self.calls.append(args)
        if args[0] == "set":
            self.set_timeouts.append(timeout)
            if self.on_set is not None:
                self.on_set()
            if self.set_fails:
                return CommandResult(args=args, returncode=1, stdout="", stderr="Failed to configure the VM.\n")
            if not self.never_fixed:
                self.fixed = True
            return CommandResult(args=args, returncode=0, stdout="The VM has been successfully configured.\n", stderr="")
        if not self.fixed:
            return CommandResult(args=args, returncode=255, stdout="", stderr=REFUSED + "\n")
        if "loginctl" in args[-1]:
            return CommandResult(args=args, returncode=0, stdout="session agent 1000 /home/agent wayland - wayland-0\n", stderr="")
        return CommandResult(args=args, returncode=0, stdout="hello\n", stderr="")

    def sets(self) -> list[tuple[str, ...]]:
        return [call for call in self.calls if call[0] == "set"]

    def runs(self, word: str) -> int:
        return sum(1 for call in self.calls if call[0] == "exec" and word in call[-1])


def _service(
    home: str | None, guest: Guest, *, recovery_s: float = 3.0, activity: ActivityLog | None = None
) -> GuestService:
    service = GuestService(VmService(Discovery(home)), guest, activity=activity)
    service.session_recovery_s = recovery_s
    return service


class DetectionTests(unittest.TestCase):
    def test_isolation_setting_reads_config_pvs(self) -> None:
        self.assertIs(isolation_setting(_home(0)), False)
        self.assertIs(isolation_setting(_home(1)), True)
        self.assertIsNone(isolation_setting(_home(None)))
        self.assertIsNone(isolation_setting(None))

    def test_parallels_refused_guest_exec_includes_busy_and_bare_255(self) -> None:
        self.assertTrue(parallels_refused_guest_exec(255, "", REFUSED + "\n"))
        self.assertTrue(parallels_refused_guest_exec(255, "", "Failed to connect to Parallels Tools\n"))
        self.assertTrue(parallels_refused_guest_exec(1, "", "The virtual machine is busy\n"))
        self.assertFalse(parallels_refused_guest_exec(1, "done", ""))

    def test_only_prlctl_own_refusal_counts(self) -> None:
        self.assertTrue(session_refused(255, "", REFUSED + "\n"))
        self.assertFalse(session_refused(0, "", REFUSED))
        self.assertFalse(session_refused(255, "partial output", REFUSED))
        # A command that prints the phrase somewhere in its own errors is not prlctl refusing.
        self.assertFalse(session_refused(1, "", "my tool: Unable to open new session in this virtual machine"))
        # Exit 255 is prlctl's code for this refusal; any other non-zero is a user command.
        self.assertFalse(session_refused(1, "", REFUSED + "\n"))
        self.assertFalse(session_refused(2, "", REFUSED + "\n"))

    def test_apt_lock_hint(self) -> None:
        text = "E: Could not get lock /var/lib/dpkg/lock-frontend. It is held by process 2154 (unattended-upgr)"
        self.assertEqual(apt_lock_hint(text), APT_LOCK_HINT)
        self.assertEqual(apt_lock_hint("", "Waiting for cache lock: Could not get lock /var/lib/dpkg/lock-frontend"), APT_LOCK_HINT)
        self.assertIsNone(apt_lock_hint("E: Unable to locate package nginxx"))
        self.assertIn("unattended-upgrades", APT_LOCK_HINT)
        for text in (
            APT_LOCK_HINT,
            ISOLATED_MESSAGE,
            ISOLATION_REAPPLY_FAILED_NOTE.format(detail="x"),
            REVERT_NOTE,
            REVERT_ISOLATED_NOTE,
            ISOLATE_ON_NOTE,
            SESSION_REPAIRED_NOTE,
        ):
            self.assertNotIn("\u2014", text)


class RecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def test_stale_isolation_after_a_revert_is_repaired_and_the_command_runs_once(self) -> None:
        guest = Guest()
        service = _service(_home(0), guest)
        result = await service.execute("Ubuntu", ["echo", "hello"], admin=True, retries=0)
        self.assertTrue(result.ok)
        self.assertEqual(result.stdout, "hello")
        self.assertEqual(guest.sets(), [("set", UUID, "--isolate-vm", "off")])
        self.assertIn("turned VM isolation off again", result.note or "")
        self.assertEqual(guest.runs("hello"), 2, "refused once (nothing ran), then run once")

    async def test_non_admin_run_on_an_isolated_vm_fails_in_session_without_retries(self) -> None:
        prljob = "PrlJob_GetRetCode: Invalid argument\n"

        class PrlJobGuest:
            def __init__(self) -> None:
                self.calls: list[tuple[str, ...]] = []

            async def __call__(self, *args: str, timeout: float, stdin=None) -> CommandResult:
                self.calls.append(args)
                if args[0] == "exec":
                    return CommandResult(args=args, returncode=255, stdout="", stderr=prljob)
                raise AssertionError(args)

        guest = PrlJobGuest()
        service = _service(_home(1), guest)  # type: ignore[arg-type]
        with self.assertRaises(RuntimeError) as caught:
            await service.execute("Ubuntu", ["echo", "hello"])
        self.assertEqual(str(caught.exception), ISOLATED_MESSAGE)
        self.assertNotIn("temporarily busy", str(caught.exception).lower())
        self.assertEqual(guest.calls, [], "configured isolation refuses before any guest exec")

    async def test_a_warm_session_refuses_immediately_when_isolation_is_on(self) -> None:
        guest = Guest(refuse_until_fixed=False)
        service = _service(_home(1), guest)
        service._sessions[UUID] = (
            time.monotonic(),
            GuestSession(user="agent", uid=1000, home="/home/agent", signed_in=True),
        )
        with self.assertRaises(RuntimeError) as caught:
            await service.execute("Ubuntu", ["echo", "hello"])
        self.assertEqual(str(caught.exception), ISOLATED_MESSAGE)
        self.assertEqual(guest.calls, [])
        with self.assertRaises(RuntimeError):
            await service.execute_binary("Ubuntu", ["tar", "cf", "-"])
        self.assertEqual(guest.calls, [])

    async def test_an_expired_session_cache_still_refuses_without_exec(self) -> None:
        guest = Guest(refuse_until_fixed=False)
        service = _service(_home(1), guest)
        service._sessions[UUID] = (
            time.monotonic() - 30,
            GuestSession(user="agent", uid=1000, home="/home/agent", signed_in=True),
        )
        with self.assertRaises(RuntimeError) as caught:
            await service.run_shell("Ubuntu", "echo hello")
        self.assertEqual(str(caught.exception), ISOLATED_MESSAGE)
        self.assertEqual(guest.calls, [])

    async def test_isolation_follows_the_current_config_file(self) -> None:
        home = _home(0)
        guest = Guest(refuse_until_fixed=False)
        service = _service(home, guest)
        service._sessions[UUID] = (
            time.monotonic(),
            GuestSession(user="agent", uid=1000, home="/home/agent", signed_in=True),
        )
        first = await service.execute("Ubuntu", ["echo", "hello"])
        self.assertTrue(first.ok)
        ran = guest.runs("hello")
        Path(home, "config.pvs").write_text(
            "<ParallelsVirtualMachine><Settings><IsolatedVm>1</IsolatedVm></Settings></ParallelsVirtualMachine>",
            encoding="utf-8",
        )
        with self.assertRaises(RuntimeError) as caught:
            await service.execute("Ubuntu", ["echo", "hello"])
        self.assertEqual(str(caught.exception), ISOLATED_MESSAGE)
        self.assertEqual(guest.runs("hello"), ran)
        Path(home, "config.pvs").write_text(
            "<ParallelsVirtualMachine><Settings><IsolatedVm>0</IsolatedVm></Settings></ParallelsVirtualMachine>",
            encoding="utf-8",
        )
        again = await service.execute("Ubuntu", ["echo", "hello"])
        self.assertTrue(again.ok)
        self.assertEqual(guest.runs("hello"), ran + 1)

    async def test_an_isolated_vm_busy_error_surfaces_isolated_message(self) -> None:
        class BusyGuest(Guest):
            async def __call__(self, *args: str, timeout: float, stdin=None) -> CommandResult:
                self.calls.append(args)
                if args[0] == "exec" and "echo" in args[-1]:
                    return CommandResult(args=args, returncode=255, stdout="", stderr="The virtual machine is busy\n")
                return await super().__call__(*args, timeout=timeout, stdin=stdin)

        guest = BusyGuest(refuse_until_fixed=False)
        service = _service(_home(1), guest)
        with self.assertRaises(RuntimeError) as caught:
            await service.execute("Ubuntu", ["echo", "hello"], admin=True, retries=0)
        self.assertEqual(str(caught.exception), ISOLATED_MESSAGE)
        self.assertEqual(guest.sets(), [])

    async def test_session_lookup_recovers_too(self) -> None:
        guest = Guest()
        service = _service(_home(0), guest)
        session = await service.session("Ubuntu", fresh=True)
        self.assertIsNotNone(session)
        self.assertEqual(session.user, "agent")
        self.assertEqual(len(guest.sets()), 1)

    async def test_an_isolated_vm_says_so_and_changes_nothing(self) -> None:
        guest = Guest()
        service = _service(_home(1), guest)
        with self.assertRaises(RuntimeError) as caught:
            await service.execute("Ubuntu", ["echo", "hello"], admin=True, retries=0)
        self.assertEqual(str(caught.exception), ISOLATED_MESSAGE)
        self.assertIn("vm_configure(isolate=false)", str(caught.exception))
        self.assertEqual(guest.sets(), [])
        self.assertEqual(guest.runs("hello"), 0, "configured isolation refuses before the guest command")

    async def test_unverified_isolation_refuses_without_guest_exec(self) -> None:
        guest = Guest()
        service = _service(None, guest)
        with self.assertRaises(RuntimeError) as caught:
            await service.execute("Ubuntu", ["echo", "hello"], admin=True, retries=0)
        self.assertEqual(str(caught.exception), ISOLATION_UNVERIFIED_MESSAGE)
        self.assertEqual(guest.calls, [])

    async def test_unreadable_config_beats_a_tools_missing_status(self) -> None:
        """vm_run checks Tools before exec. An unreadable config must not look like a missing install."""

        from parallels_mcp.jobs import JobService

        home = _home(0)
        guest = Guest(refuse_until_fixed=False)
        service = GuestService(VmService(Discovery(home, tools="not_installed")), guest)
        real_read = Path.read_text

        def unreadable(self: Path, *args: object, **kwargs: object) -> str:
            if self.name == "config.pvs":
                raise OSError("Permission denied")
            return real_read(self, *args, **kwargs)

        with mock.patch.object(Path, "read_text", unreadable):
            with self.assertRaises(RuntimeError) as caught:
                await service.execute("Ubuntu", ["true"], admin=True, retries=0)
            self.assertEqual(str(caught.exception), ISOLATION_UNVERIFIED_MESSAGE)
            self.assertNotIn("vm_install_tools", str(caught.exception))
            jobs = JobService(service, None)  # type: ignore[arg-type]
            with self.assertRaises(RuntimeError) as caught:
                await jobs.run_bounded("Ubuntu", "echo hi", timeout_s=5, handoff_after_s=1, poll_s=0.01)
            self.assertEqual(str(caught.exception), ISOLATION_UNVERIFIED_MESSAGE)
            self.assertNotIn("vm_install_tools", str(caught.exception))
        self.assertEqual(guest.calls, [])

    async def test_execute_session_and_execute_binary_map_status_errors(self) -> None:
        class StatusBoom(Discovery):
            async def __call__(self, *args: str, timeout: float) -> list[dict[str, Any]]:
                if args[:3] == ("list", "-i", "-j"):
                    raise RuntimeError("prlctl list -i failed")
                return await Discovery.__call__(self, *args, timeout=timeout)

        guest = Guest(refuse_until_fixed=False)
        service = GuestService(VmService(StatusBoom(_home(0))), guest)

        async def skip_tools(_uuid: str, **_kwargs: object) -> None:
            return None

        service._require_commandable = skip_tools  # type: ignore[method-assign]
        for call in (
            service.execute("Ubuntu", ["true"], admin=True, retries=0),
            service.session("Ubuntu", fresh=True),
            service.execute_binary("Ubuntu", ["tar", "-cf", "-"], admin=True),
        ):
            with self.assertRaises(RuntimeError) as caught:
                await call
            self.assertEqual(str(caught.exception), ISOLATION_UNVERIFIED_MESSAGE)
            self.assertNotIn("prlctl list -i failed", str(caught.exception))
        self.assertEqual(guest.calls, [])

    async def test_session_refuses_when_isolation_is_on_without_exec(self) -> None:
        guest = Guest()
        service = _service(_home(1), guest)
        with self.assertRaises(RuntimeError) as caught:
            await service.session("Ubuntu", fresh=True)
        self.assertEqual(str(caught.exception), ISOLATED_MESSAGE)
        self.assertEqual(guest.calls, [])

    async def test_session_refuses_when_home_is_missing_without_exec(self) -> None:
        guest = Guest()
        service = _service(None, guest)
        with self.assertRaises(RuntimeError) as caught:
            await service.session("Ubuntu", fresh=True)
        self.assertEqual(str(caught.exception), ISOLATION_UNVERIFIED_MESSAGE)
        self.assertEqual(guest.calls, [])

    async def test_session_refuses_when_config_is_unreadable_without_exec(self) -> None:
        home = _home(0)
        config = Path(home, "config.pvs")
        config.chmod(0)
        try:
            guest = Guest()
            service = _service(home, guest)
            with self.assertRaises(RuntimeError) as caught:
                await service.session("Ubuntu", fresh=True)
            self.assertEqual(str(caught.exception), ISOLATION_UNVERIFIED_MESSAGE)
            self.assertEqual(guest.calls, [])
        finally:
            config.chmod(0o644)

    async def test_execute_binary_refuses_when_isolated_without_calling_prlctl(self) -> None:
        guest = Guest()
        service = _service(_home(1), guest)

        async def forbidden(*_args: object, **_kwargs: object) -> None:
            raise AssertionError("prlctl binary exec must not run when isolation is on")

        with mock.patch("parallels_mcp.prl.run_prlctl_binary", side_effect=forbidden):
            with self.assertRaises(RuntimeError) as caught:
                await service.execute_binary("Ubuntu", ["tar", "-cf", "-", "/tmp"], admin=True)
        self.assertEqual(str(caught.exception), ISOLATED_MESSAGE)
        self.assertEqual(guest.calls, [])

    async def test_unknown_isolation_fails_fast_with_the_wait_ready_hint(self) -> None:
        guest = Guest(never_fixed=True)
        service = _service(_home(0), guest, recovery_s=1.6)
        with self.assertRaises(GuestSessionError) as caught:
            await service.execute("Ubuntu", ["echo", "hello"], admin=True, retries=0)
        self.assertIn("vm_wait_ready", str(caught.exception))
        self.assertIn("revert", str(caught.exception))
        self.assertEqual(len(guest.sets()), 1, "isolation off is reapplied once even when Tools never recover")

    async def test_vm_run_session_lookup_error_carries_the_hint(self) -> None:
        guest = Guest(never_fixed=True)
        service = _service(_home(0), guest, recovery_s=1.6)
        with self.assertRaises(GuestSessionError) as caught:
            await service.session("Ubuntu", fresh=True)
        self.assertIn("Could not find out who is signed in", str(caught.exception))
        self.assertIn("vm_wait_ready", str(caught.exception))

    async def test_waiting_is_bounded_and_isolation_is_reapplied_at_most_once_a_minute(self) -> None:
        guest = Guest(never_fixed=True)
        service = _service(_home(0), guest, recovery_s=1.6)
        loop = __import__("asyncio").get_running_loop()
        started = loop.time()
        with self.assertRaises(GuestSessionError):
            await service.execute("Ubuntu", ["echo", "hello"], admin=True, retries=0)
        self.assertLess(loop.time() - started, 5.0)
        with self.assertRaises(GuestSessionError):
            await service.execute("Ubuntu", ["echo", "hello"], admin=True, retries=0)
        self.assertEqual(len(guest.sets()), 1)
        self.assertEqual(guest.runs("hello"), 2, "a refused command is never run again without a repair")

    async def test_the_ready_probe_reapplies_without_waiting_or_raising(self) -> None:
        guest = Guest(never_fixed=True)
        service = _service(_home(0), guest, recovery_s=30.0)
        loop = __import__("asyncio").get_running_loop()
        started = loop.time()
        result = await service.execute("Ubuntu", ["true"], admin=True, retries=0, bypass_tools_install=True)
        self.assertFalse(result.ok)
        self.assertLess(loop.time() - started, 2.0)
        self.assertEqual(len(guest.sets()), 1)

    async def test_a_failing_user_command_is_not_retried(self) -> None:
        calls: list[tuple[str, ...]] = []

        async def runner(*args: str, timeout: float, stdin=None) -> CommandResult:
            calls.append(args)
            return CommandResult(args=args, returncode=1, stdout="", stderr="tool: unable to open new session to db")

        service = GuestService(VmService(Discovery(_home(0))), runner)
        result = await service.execute("Ubuntu", ["mytool"], admin=True, retries=0)
        self.assertFalse(result.ok)
        self.assertEqual(len(calls), 1)

    async def test_isolation_turned_on_between_the_reads_is_not_switched_off(self) -> None:
        # First read (in recover_session) sees IsolatedVm=0; the second (right before
        # the set) sees 1, so the set must never run.
        guest = Guest()
        calls = {"n": 0}

        def gated(home_path: str | None) -> bool | None:
            calls["n"] += 1
            return False if calls["n"] == 1 else True

        service = _service(_home(0), guest)
        with mock.patch("parallels_mcp.guest.isolation_setting", gated):
            with self.assertRaises(RuntimeError) as caught:
                await service.execute("Ubuntu", ["echo", "hello"], admin=True, retries=0)
        self.assertEqual(str(caught.exception), ISOLATED_MESSAGE)
        self.assertEqual(guest.sets(), [])
        self.assertEqual(guest.runs("hello"), 1)
        self.assertGreaterEqual(calls["n"], 2)

    async def test_a_failed_set_is_in_the_note_and_logged(self) -> None:
        guest = Guest(set_fails=True)
        log = ActivityLog(path=Path(tempfile.mkdtemp(prefix="vmb-act-")) / "activity.jsonl")
        service = _service(_home(0), guest, activity=log)
        with self.assertRaises(GuestSessionError) as caught:
            await service.execute("Ubuntu", ["echo", "hello"], admin=True, retries=0)
        self.assertIn("setting isolation off again failed", str(caught.exception).lower())
        self.assertIn("Failed to configure", str(caught.exception))
        self.assertEqual(guest.runs("hello"), 1, "a failed set must not rerun the command")
        events = log.read(limit=10)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["action"], "isolation_reapply")
        self.assertIs(events[0]["ok"], False)
        self.assertIn("Failed to configure", events[0]["error"])

    async def test_a_successful_reapply_is_logged(self) -> None:
        guest = Guest()
        log = ActivityLog(path=Path(tempfile.mkdtemp(prefix="vmb-act-")) / "activity.jsonl")
        service = _service(_home(0), guest, activity=log)
        result = await service.execute("Ubuntu", ["echo", "hello"], admin=True, retries=0)
        self.assertTrue(result.ok)
        events = log.read(limit=10)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["action"], "isolation_reapply")
        self.assertIs(events[0]["ok"], True)
        self.assertEqual(events[0]["vm"], UUID)

    async def test_recovery_is_charged_against_the_call_timeout(self) -> None:
        guest = Guest(never_fixed=True)
        service = _service(_home(0), guest, recovery_s=30.0)
        loop = __import__("asyncio").get_running_loop()
        started = loop.time()
        with self.assertRaises(GuestSessionError):
            await service.execute("Ubuntu", ["echo", "hello"], admin=True, retries=0, timeout=2.5)
        elapsed = loop.time() - started
        self.assertLess(elapsed, 5.0, f"recovery must not outlast the call timeout (took {elapsed:.1f}s)")
        self.assertGreaterEqual(elapsed, 1.5)
        self.assertEqual(guest.runs("hello"), 1)
        # The set itself is also charged: its timeout must be under the remaining budget.
        self.assertTrue(guest.set_timeouts)
        self.assertLessEqual(guest.set_timeouts[0], 2.5)



class _Audit:
    async def __aenter__(self):
        return AuditSpan()

    async def __aexit__(self, *_exc: object) -> None:
        return None


async def _target(*_args: object, **_kwargs: object) -> Target:
    return Target(uuid=UUID, name="Ubuntu", scope=MAC, client="test")

class ServerHintTests(unittest.IsolatedAsyncioTestCase):
    async def test_vm_run_explains_the_apt_lock(self) -> None:
        from parallels_mcp import server

        async def run_bounded(*_args: object, **_kwargs: object) -> dict[str, Any]:
            return {
                "ok": False,
                "returncode": 100,
                "stdout": "E: Could not get lock /var/lib/dpkg/lock-frontend. It is held by process 2154 (unattended-upgr)",
                "stderr": "",
            }

        with mock.patch.object(server.S.gate, "target", _target), mock.patch.object(
            server.S.gate, "audit", lambda *_a, **_k: _Audit()
        ), mock.patch.object(server.S.jobs, "run_bounded", run_bounded):
            payload = await server.vm_run(object(), "sudo apt-get install -y nginx", vm="Ubuntu")
        self.assertIn("unattended-upgrades", payload["note"])

        async def ok(*_args: object, **_kwargs: object) -> dict[str, Any]:
            return {"ok": True, "returncode": 0, "stdout": "Waiting for cache lock: Could not get lock /var/lib/dpkg/lock-frontend", "stderr": ""}

        with mock.patch.object(server.S.gate, "target", _target), mock.patch.object(
            server.S.gate, "audit", lambda *_a, **_k: _Audit()
        ), mock.patch.object(server.S.jobs, "run_bounded", ok):
            payload = await server.vm_run(object(), "sudo apt-get install -y nginx", vm="Ubuntu")
        self.assertNotIn("note", payload, "a command that got the lock in the end needs no hint")

    async def _revert(self, isolated: int) -> SnapshotOperationResult:
        from parallels_mcp import server

        async def revert(uuid: str, snapshot: str | None = None) -> SnapshotOperationResult:
            return SnapshotOperationResult(vm=uuid, uuid=uuid, action="snapshot_revert", snapshot_id="snap-1", message="Reverted")

        async def status(_uuid: str) -> Any:
            return SimpleNamespace(home_path=_home(isolated))

        async def nothing(*_args: object, **_kwargs: object) -> None:
            return None

        with mock.patch.object(server.S.gate, "target", _target), mock.patch.object(
            server.S.gate, "checkpoint_before_destructive", nothing
        ), mock.patch.object(server.S.gate, "require_destructive_approval", lambda *_a, **_k: None), mock.patch.object(
            server.S.gate, "audit", lambda *_a, **_k: _Audit()
        ), mock.patch.object(server.S.snapshots, "revert", revert), mock.patch.object(
            server.S.vms, "status", status
        ), mock.patch.object(server.S.native, "call", nothing), mock.patch.object(server.S.computer, "forget"), mock.patch.object(
            server.agent_notes_store, "add_note"
        ):
            return await server.snapshot_revert(object(), confirm=True, vm="Ubuntu", snapshot="before")

    async def test_snapshot_revert_says_to_wait_and_that_isolation_went_back(self) -> None:
        result = await self._revert(0)
        self.assertTrue(result.message.startswith("Reverted. "))
        self.assertIn("vm_wait_ready", result.message)
        self.assertIn("isolate", result.message)
        self.assertNotIn(REVERT_ISOLATED_NOTE, result.message)

    async def test_snapshot_revert_warns_when_the_snapshot_is_isolated(self) -> None:
        result = await self._revert(1)
        self.assertIn(REVERT_ISOLATED_NOTE, result.message)

    async def test_isolating_says_commands_stop_working(self) -> None:
        calls: list[tuple[str, ...]] = []

        async def runner(*args: str, timeout: float = 0) -> CommandResult:
            calls.append(args)
            return CommandResult(args=args, returncode=0, stdout="", stderr="")

        async def resolve(_vm: str) -> str:
            return UUID

        vms = SimpleNamespace(resolve=resolve)
        result = await configure_vm(vms, UUID, runner=runner, isolate=True)
        self.assertIn(ISOLATE_ON_NOTE, result.message)
        self.assertIn(("set", UUID, "--isolate-vm", "on"), calls)
        off = await configure_vm(vms, UUID, runner=runner, isolate=False)
        self.assertNotIn(ISOLATE_ON_NOTE, off.message)

if __name__ == "__main__":
    unittest.main()
