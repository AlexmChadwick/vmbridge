import asyncio
import re
import unittest
from unittest.mock import AsyncMock
from types import SimpleNamespace
from typing import Any

from parallels_mcp.guest import GuestExecResult, GuestSessionError
from tests.isolation_home import default_vm_home
from parallels_mcp.lifecycle import VmLifecycle, not_running_message, ready_timeout_message
from parallels_mcp.prl import PrlCommandError, PrlTimeoutError, CommandResult

UUID = "11111111-1111-1111-1111-111111111111"


class FakeVms:
    def __init__(self, status: str = "running", os_name: str = "ubuntu") -> None:
        self._status = status
        self._os = os_name

    async def status(self, vm: str) -> Any:
        return SimpleNamespace(os=self._os, status=self._status, home_path=default_vm_home())


class BootingGuest:
    """Answers like a guest that is still booting for the first few probes."""

    def __init__(self, failures: list[BaseException]) -> None:
        self.failures = list(failures)
        self.calls: list[list[str]] = []

    async def execute(self, vm: str, command: list[str], **kwargs: Any) -> GuestExecResult:
        self.calls.append(command)
        if self.failures:
            raise self.failures.pop(0)
        text = " ".join(command)
        match = re.search(r"vmbridge-[0-9a-fA-F]+", text)
        token = match.group(0) if match else "ready"
        stdout = token if token == "ready" else f"{token}\n1\n"
        return GuestExecResult(vm=vm, uuid=UUID, command=command, returncode=0, ok=True, stdout=stdout, stderr="")


class NotReadyGuest:
    """Tools accepts the session and runs the probe, but the guest is not ready."""

    async def execute(self, vm: str, command: list[str], **kwargs: Any) -> GuestExecResult:
        return GuestExecResult(vm=vm, uuid=UUID, command=command, returncode=1, ok=False, stdout="", stderr="")


class StatusFails:
    async def status(self, vm: str) -> Any:
        raise RuntimeError("prlctl down")


class WaitReadyTests(unittest.IsolatedAsyncioTestCase):
    def service(self, guest: Any, status: str = "running") -> VmLifecycle:
        return VmLifecycle(FakeVms(status=status), guest)  # type: ignore[arg-type]

    async def test_a_guest_whose_tools_are_still_starting_is_waited_for(self) -> None:
        # While Parallels Tools starts, even the "who is signed in" lookup fails.
        not_yet = GuestSessionError("Could not find out who is signed in to the guest: Unable to open new session")
        failed = PrlCommandError(CommandResult(args=("prlctl", "exec"), returncode=255, stdout="", stderr="Unable to open new session"))
        guest = BootingGuest([not_yet, failed, not_yet])
        result = await self.service(guest).wait_ready(UUID, timeout=10, poll_interval=0.01)
        self.assertEqual(result.action, "wait_ready")
        self.assertEqual(len(guest.calls), 4)

    async def test_a_guest_that_never_answers_times_out(self) -> None:
        guest = BootingGuest([GuestSessionError("no")] * 1000)
        with self.assertRaises(PrlTimeoutError) as caught:
            await self.service(guest).wait_ready(UUID, timeout=0.05, poll_interval=0.01)
        message = str(caught.exception)
        self.assertIn("running", message)
        self.assertIn("never answered", message)
        self.assertIn("vm_install_tools", message)

    async def test_a_stopped_paused_or_suspended_vm_fails_immediately(self) -> None:
        for state in ("stopped", "paused", "suspended"):
            guest = BootingGuest([GuestSessionError("no")] * 1000)
            with self.subTest(state=state):
                started = asyncio.get_running_loop().time()
                with self.assertRaises(PrlTimeoutError) as caught:
                    await self.service(guest, status=state).wait_ready(UUID, timeout=30, poll_interval=5, until_ip=True)
                self.assertLess(asyncio.get_running_loop().time() - started, 1)
                self.assertEqual(guest.calls, [])
                self.assertEqual(str(caught.exception), not_running_message(UUID, state))
                self.assertNotIn("vm_install_tools", str(caught.exception))

    async def test_tools_that_answer_without_ready_are_not_told_to_reinstall(self) -> None:
        with self.assertRaises(PrlTimeoutError) as caught:
            await self.service(NotReadyGuest()).wait_ready(UUID, timeout=0.05, poll_interval=0.01)
        message = str(caught.exception)
        self.assertIn("Parallels Tools answered", message)
        self.assertNotIn("vm_install_tools", message)

    async def test_a_status_lookup_failure_still_times_out(self) -> None:
        guest = BootingGuest([GuestSessionError("no")] * 1000)
        with self.assertRaises(PrlTimeoutError) as caught:
            await VmLifecycle(StatusFails(), guest).wait_ready(UUID, timeout=0.05, poll_interval=0.01)  # type: ignore[arg-type]
        message = str(caught.exception)
        self.assertIn("unknown", message)
        self.assertNotIn("vm_install_tools", message)

    async def test_other_errors_are_not_swallowed(self) -> None:
        guest = BootingGuest([ValueError("a bug")])
        with self.assertRaises(ValueError):
            await self.service(guest).wait_ready(UUID, timeout=5, poll_interval=0.01)


class Addresses:
    def __init__(self, values: list[list[str]], status: str = "running") -> None:
        self.values = values
        self._status = status

    async def status(self, vm: str) -> Any:
        current = self.values[0] if len(self.values) == 1 else self.values.pop(0)
        return SimpleNamespace(
            os="ubuntu", status=self._status, ip_addresses=list(current), ip_address=current[0] if current else None
        )


class WaitForIpTests(unittest.IsolatedAsyncioTestCase):
    def service(self, addresses: Addresses, guest: BootingGuest | None = None) -> VmLifecycle:
        return VmLifecycle(addresses, guest or BootingGuest([]))  # type: ignore[arg-type]

    async def test_until_ip_returns_the_first_usable_address(self) -> None:
        addresses = Addresses([[], ["169.254.8.1", "fe80::1"], ["10.211.55.4"]])
        result = await self.service(addresses).wait_ready(UUID, timeout=5, poll_interval=0.01, until_ip=True)
        self.assertEqual(result.ip_address, "10.211.55.4")
        self.assertIn("10.211.55.4", result.message)

    async def test_tools_without_an_address_time_out(self) -> None:
        addresses = Addresses([["169.254.1.1", "fe80::2"]])
        with self.assertRaises(PrlTimeoutError) as caught:
            await self.service(addresses).wait_ready(UUID, timeout=0.2, poll_interval=0.01, until_ip=True)
        message = str(caught.exception)
        self.assertIn("no usable IPv4", message)
        self.assertIn("running", message)

    async def test_without_until_ip_an_address_is_not_required(self) -> None:
        addresses = Addresses([["169.254.1.1"]])
        result = await self.service(addresses).wait_ready(UUID, timeout=5, poll_interval=0.01)
        self.assertIsNone(result.ip_address)
        self.assertNotIn("Address", result.message)


class ReadyTimeoutMessageTests(unittest.TestCase):
    def test_each_state_reads_as_one_reason(self) -> None:
        stopped = ready_timeout_message("Ubuntu", 30, "stopped", tools_answered=False)
        self.assertEqual(stopped, "Guest 'Ubuntu' did not answer within 30.0s. Parallels reports it as stopped.")
        running = ready_timeout_message("Ubuntu", 300, "RUNNING", tools_answered=False)
        self.assertEqual(
            running,
            "Guest 'Ubuntu' did not answer within 300.0s. Parallels reports it as running. "
            "Parallels Tools never answered. Run vm_install_tools if the guest is installed.",
        )
        answered = ready_timeout_message("Ubuntu", 300, "running", tools_answered=True)
        self.assertEqual(
            answered,
            "Guest 'Ubuntu' did not answer within 300.0s. Parallels reports it as running. "
            "Parallels Tools answered, but the guest did not report ready.",
        )
        self.assertNotIn("vm_install_tools", answered)
        self.assertEqual(
            ready_timeout_message("Ubuntu", 10, "  ", tools_answered=False),
            "Guest 'Ubuntu' did not answer within 10.0s. Parallels reports it as unknown.",
        )


if __name__ == "__main__":
    unittest.main()


class StopTests(unittest.IsolatedAsyncioTestCase):
    def service(self, states: list[str], runner_error: BaseException | None) -> tuple[VmLifecycle, list[tuple[str, ...]]]:
        calls: list[tuple[str, ...]] = []

        class Vms:
            async def resolve(self, vm: str) -> str:
                return UUID

            async def status(self, vm: str) -> Any:
                return SimpleNamespace(status=states.pop(0) if len(states) > 1 else states[0], os="ubuntu")

        async def runner(*args: str, timeout: float) -> CommandResult:
            calls.append(args)
            if runner_error:
                raise runner_error
            return CommandResult(args=("prlctl", *args), returncode=0, stdout="The VM has been successfully stopped.", stderr="")

        return VmLifecycle(Vms(), BootingGuest([]), runner), calls  # type: ignore[arg-type]

    async def test_a_slow_shutdown_that_completes_is_a_success(self) -> None:
        lifecycle, calls = self.service(["running", "running", "stopped"], PrlTimeoutError("prlctl stop timed out"))
        result = await lifecycle.stop(UUID, settle_checks=5, check_interval=0)
        self.assertEqual(calls, [("stop", UUID, "--acpi")])
        self.assertIn("shut down", result.message)

    async def test_a_guest_that_keeps_running_explains_what_to_do(self) -> None:
        lifecycle, _ = self.service(["running"], PrlTimeoutError("prlctl stop timed out"))
        result = await lifecycle.stop(UUID, settle_checks=3, check_interval=0)
        self.assertIn("force=true", result.message)
        self.assertIn("still running", result.message)
        self.assertFalse(result.ok)

    async def test_nobody_signed_in_is_named_before_the_result(self) -> None:
        from parallels_mcp.guest import GuestSession

        class SignedOut(BootingGuest):
            async def session(self, vm: str, *, fresh: bool = False) -> GuestSession:
                return GuestSession(user="dev", uid=1000, home="/home/dev", signed_in=False)

        calls: list[tuple[str, ...]] = []

        class Vms:
            async def resolve(self, vm: str) -> str:
                return UUID

            async def status(self, vm: str) -> Any:
                return SimpleNamespace(status="running", os="ubuntu", name="Ubuntu")

        async def runner(*args: str, timeout: float) -> CommandResult:
            calls.append(args)
            return CommandResult(args=("prlctl", *args), returncode=0, stdout="The VM has been successfully stopped.", stderr="")

        lifecycle = VmLifecycle(Vms(), SignedOut([]), runner)  # type: ignore[arg-type]
        # When the in-guest shutdown cannot be sent, the ACPI path still runs and says why it may wait.
        lifecycle._shutdown_from_inside = AsyncMock(return_value=False)  # type: ignore[method-assign]
        result = await lifecycle.stop(UUID)
        self.assertEqual(calls, [("stop", UUID, "--acpi")])
        self.assertTrue(result.message.startswith("Nobody is signed in"))
        self.assertIn("successfully stopped", result.message)

    async def test_force_pulls_the_plug_without_waiting(self) -> None:
        lifecycle, calls = self.service(["running"], None)
        await lifecycle.stop(UUID, force=True)
        self.assertEqual(calls, [("stop", UUID, "--kill")])
