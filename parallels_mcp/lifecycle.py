"""Power lifecycle and guest readiness operations."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
import re
import secrets
import time

from pydantic import BaseModel, ConfigDict

from .guest import (
    TOOLS_INSTALLING_MESSAGE,
    GuestExecResult,
    GuestService,
    GuestSessionError,
    isolation_before_tools_hint_for,
)
from .limits import GRACEFUL_STOP_S
from .prl import CommandResult, PrlCommandError, PrlError, PrlTimeoutError, run_prlctl
from .vm import VmService, parse_boot_uptime, usable_ipv4


Runner = Callable[..., Awaitable[CommandResult]]

# A restart this soon after boot hangs in prlctl, so vm_restart refuses and says how long to wait.
RESTART_MIN_UPTIME_S = 20
# How long a graceful vm_stop that has not finished yet counts as still shutting down.
STOPPING_WINDOW_S = 180.0
_NOT_ANSWERING = (
    f"The guest is still booting (its tools do not answer yet). Call vm_wait_ready, then wait about "
    f"{RESTART_MIN_UPTIME_S}s more before retrying vm_restart."
)


def ready_timeout_message(vm: str, timeout: float, state: str, *, tools_answered: bool) -> str:
    """Why a readiness wait gave up.

    ``vm_install_tools`` is named only when Parallels says the VM is running and
    no Tools probe ever returned. A later wait that already has a command answer
    (for example an address that never appears) can reuse the state sentence.
    """

    shown = (state or "").strip().lower() or "unknown"
    text = f"Guest {vm!r} did not answer within {timeout:.1f}s. Parallels reports it as {shown}."
    if shown != "running":
        return text
    if tools_answered:
        return text + " Parallels Tools answered, but the guest did not report ready."
    return text + " Parallels Tools never answered. Run vm_install_tools if the guest is installed."


def ready_probe_commands(os_name: str, token: str) -> list[list[str]]:
    """A command that prints ``token`` and then this boot's uptime in seconds.

    Matching the word ``ready`` is not enough: a probe can succeed before the
    guest kernel is up. The token is unique to this wait, and the uptime line
    has to be a number the guest itself printed.
    """

    linux = [
        "/bin/sh",
        "-c",
        f"printf '%s\\n' {token}; cut -d. -f1 /proc/uptime 2>/dev/null || echo 1; "
        "cat /proc/sys/kernel/random/boot_id 2>/dev/null || true",
    ]
    windows = ["cmd", "/c", f"echo {token}&echo 1"]
    lowered = (os_name or "").lower()
    if "win" in lowered:
        return [windows]
    if any(key in lowered for key in ("linux", "ubuntu", "debian", "fedora", "centos", "darwin", "macos")):
        return [linux]
    return []


_BOOT_ID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.IGNORECASE)


def parse_probe_boot(stdout: str, token: str) -> tuple[int | None, str | None]:
    """Uptime and boot id from a readiness probe. The token line is skipped."""

    uptime: int | None = None
    boot_id: str | None = None
    for line in (stdout or "").replace("\r", "").splitlines():
        text = line.strip()
        if not text or text == token:
            continue
        if uptime is None and text.isdigit():
            uptime = int(text)
        elif _BOOT_ID.match(text):
            boot_id = text.lower()
    return uptime, boot_id


def guest_booted(stdout: str, token: str) -> bool:
    """True when the guest echoed this wait's token and a numeric uptime line."""

    lines = [line.strip() for line in (stdout or "").replace("\r", "").splitlines() if line.strip()]
    if not lines or lines[0] != token:
        return False
    return any(line.isdigit() for line in lines[1:])


def not_running_message(vm: str, state: str) -> str:
    """A readiness wait cannot succeed while Parallels says the VM is not running."""

    shown = (state or "").strip().lower() or "unknown"
    action = "Resume" if shown in {"paused", "suspended"} else "Start"
    return f"Guest {vm!r} is {shown}. {action} it before waiting for it to answer."


class VmOperationResult(BaseModel):
    """Result of a successful power operation."""

    model_config = ConfigDict(extra="forbid")

    vm: str
    uuid: str
    action: str
    message: str
    ip_address: str | None = None
    ok: bool = True


class VmLifecycle:
    def __init__(
        self,
        vms: VmService,
        guest: GuestService,
        runner: Runner = run_prlctl,
        *,
        timeout: float = 50.0,
    ) -> None:
        self._vms = vms
        self._guest = guest
        self._runner = runner
        self._timeout = timeout
        # uuid -> monotonic time a graceful vm_stop left the guest still shutting down.
        self._stopping: dict[str, float] = {}

    async def _power(self, vm: str, action: str, *options: str) -> VmOperationResult:
        uuid = await self._vms.resolve(vm)
        result = await self._runner(action, uuid, *options, timeout=self._timeout)
        if not result.ok:
            raise PrlCommandError(result)
        return VmOperationResult(
            vm=vm,
            uuid=uuid,
            action=action,
            message=result.stdout.strip() or f"{action} completed",
            ip_address=await self._usable_ip(uuid),
            ok=True,
        )

    def _clear_install(self, uuid: str) -> None:
        clear = getattr(self._guest, "clear_tools_install", None)
        if clear is not None:
            clear(uuid)

    async def start(self, vm: str) -> VmOperationResult:
        uuid = await self._vms.resolve(vm)
        # If the VM is in the middle of stopping/suspending/busy, wait/poll briefly (up to 15s)
        loop = asyncio.get_running_loop()
        stop_deadline = loop.time() + 15.0
        while loop.time() < stop_deadline:
            try:
                state_now = (await self.state(uuid)).strip().lower()
            except Exception:
                state_now = ""
            if state_now in {"stopping", "suspending", "busy"}:
                await asyncio.sleep(0.5)
            else:
                break
        result = await self._power(vm, "start")
        self._clear_install(result.uuid)
        try:
            after_state = (await self.state(uuid)).strip().lower()
        except Exception:
            after_state = ""
        label = await self._display_name(vm)
        if after_state and after_state != "running":
            result.message = f"{label} is {after_state} (start initiated: {result.message})"
        return result

    async def _signed_out_warning(self, vm: str) -> str:
        try:
            session = await self._guest.session(vm)
        except Exception:
            return ""
        if session is None or not session.signed_in:
            return "Nobody is signed in to the guest, so a graceful shutdown can sit at the login screen. "
        return ""

    async def _nobody_signed_in(self, vm: str) -> bool:
        """True only when the guest positively reports no signed-in user."""

        try:
            session = await self._guest.session(vm)
        except Exception:
            return False
        return session is not None and not session.signed_in

    async def _shutdown_from_inside(self, uuid: str) -> bool:
        """Ask a Linux or macOS guest with nobody signed in to power off through its own OS.

        At the login screen the ACPI button press can sit for about a minute; an
        in-guest poweroff is the same clean shutdown without the wait. Nobody is
        signed in, so there is no desktop work to lose. Windows keeps the ACPI path.
        """

        execute = getattr(self._guest, "execute", None)
        if execute is None:
            return False
        family = "linux"
        os_family = getattr(self._vms, "os_family", None)
        if os_family is not None:
            try:
                family = await os_family(uuid)
            except Exception:
                return False
        if family == "linux":
            inner = "sleep 1; systemctl poweroff || shutdown -h now"
        elif family == "macos":
            inner = "sleep 1; shutdown -h now"
        else:
            return False
        try:
            result = await execute(
                uuid, ["sh", "-c", f"nohup sh -c '{inner}' >/dev/null 2>&1 &"], admin=True, timeout=10, retries=0
            )
        except Exception:
            return False
        return bool(getattr(result, "ok", False))

    def _mark_stopping(self, uuid: str) -> None:
        self._stopping[uuid] = time.monotonic()

    def _stopping_since(self, uuid: str) -> float | None:
        started = self._stopping.get(uuid)
        if started is None:
            return None
        if time.monotonic() - started > STOPPING_WINDOW_S:
            self._stopping.pop(uuid, None)
            return None
        return started

    async def _stopping_message(self, vm: str) -> str:
        label = await self._display_name(vm)
        try:
            uuid = await self._vms.resolve(vm)
        except Exception:
            uuid = vm
        started = self._stopping_since(uuid)
        when = f" (vm_stop started it {time.monotonic() - started:.0f}s ago)" if started is not None else ""
        return (
            f"{label} is still shutting down{when}. Retry in about 15s, once vm_status shows stopped, "
            "or call vm_stop with force=true to power it off now (unsaved work is lost)."
        )

    async def stopping_note(self, vm: str) -> str | None:
        """The still-shutting-down message when a graceful vm_stop has not finished, else None."""

        try:
            uuid = await self._vms.resolve(vm)
            state = (await self.state(uuid)).strip().lower()
        except Exception:
            return None
        if state == "stopped":
            self._stopping.pop(uuid, None)
            return None
        if state == "stopping" or self._stopping_since(uuid) is not None:
            return await self._stopping_message(vm)
        return None

    async def stop(self, vm: str, *, force: bool = False, settle_checks: int = 10, check_interval: float = 3.0) -> VmOperationResult:
        try:
            state_now = (await self.state(vm)).strip().lower()
        except Exception:
            state_now = ""
        if state_now == "stopped":
            uuid = await self._vms.resolve(vm)
            label = await self._display_name(vm)
            self._clear_install(uuid)
            return VmOperationResult(
                vm=vm,
                uuid=uuid,
                action="stop",
                message=f"{label} is already stopped.",
                ip_address=await self._usable_ip(uuid),
                ok=True,
            )
        if force:
            result = await self._power(vm, "stop", "--kill")
            self._clear_install(result.uuid)
            self._stopping.pop(result.uuid, None)
            return result
        uuid = await self._vms.resolve(vm)
        loop = asyncio.get_running_loop()
        # Counts as shutting down from now on, so a suspend or restart sent while this call
        # waits is refused instead of racing the shutdown. Cleared once the VM is stopped.
        self._mark_stopping(uuid)
        try:
            return await self._graceful_stop(vm, uuid, loop, settle_checks=settle_checks, check_interval=check_interval)
        except BaseException:
            self._stopping.pop(uuid, None)
            raise

    async def _graceful_stop(
        self, vm: str, uuid: str, loop: asyncio.AbstractEventLoop, *, settle_checks: int, check_interval: float
    ) -> VmOperationResult:
        if await self._nobody_signed_in(vm) and await self._shutdown_from_inside(uuid):
            deadline = loop.time() + GRACEFUL_STOP_S
            state = "unknown"
            while True:
                await asyncio.sleep(min(check_interval, max(0.0, deadline - loop.time())))
                state = (await self.state(uuid)).lower() or "unknown"
                if state == "stopped":
                    self._clear_install(uuid)
                    self._stopping.pop(uuid, None)
                    return VmOperationResult(
                        vm=vm,
                        uuid=uuid,
                        action="stop",
                        message=(
                            "Nobody was signed in, so the guest was shut down from inside its OS "
                            "(a clean shutdown, faster than the ACPI button at the login screen)."
                        ),
                        ip_address=await self._usable_ip(uuid),
                        ok=True,
                    )
                if loop.time() >= deadline:
                    break
            self._mark_stopping(uuid)
            return VmOperationResult(
                vm=vm,
                uuid=uuid,
                action="stop",
                message=(
                    f"The guest is still {state} (shutting down) after {GRACEFUL_STOP_S:.0f}s. Retry in about 15s, "
                    "once vm_status shows stopped, or call vm_stop with force=true to power it off now."
                ),
                ip_address=await self._usable_ip(uuid),
                ok=False,
            )
        warning = await self._signed_out_warning(vm)
        # The ACPI press itself is the wait. Polling after that stays inside the same
        # budget so the call returns before a desktop client drops it.
        deadline = loop.time() + GRACEFUL_STOP_S
        try:
            result = await self._runner("stop", uuid, "--acpi", timeout=GRACEFUL_STOP_S)
        except PrlTimeoutError:
            result = None
        else:
            if not result.ok:
                raise PrlCommandError(result)
            self._clear_install(uuid)
            self._stopping.pop(uuid, None)
            message = warning + (result.stdout.strip() or "stop completed")
            return VmOperationResult(
                vm=vm, uuid=uuid, action="stop", message=message, ip_address=await self._usable_ip(uuid), ok=True
            )
        # The ACPI call can consume the whole budget. Always read the state once
        # after that, even when the deadline has already passed.
        state = "unknown"
        polls = 0
        while polls < max(1, settle_checks):
            polls += 1
            state = (await self.state(uuid)).lower() or "unknown"
            if state == "stopped":
                self._clear_install(uuid)
                self._stopping.pop(uuid, None)
                return VmOperationResult(
                    vm=vm,
                    uuid=uuid,
                    action="stop",
                    message=warning + "The guest shut down (it took longer than Parallels waits for).",
                    ip_address=await self._usable_ip(uuid),
                    ok=True,
                )
            if loop.time() >= deadline:
                break
            remaining = deadline - loop.time()
            await asyncio.sleep(min(check_interval, remaining))
        self._mark_stopping(uuid)
        return VmOperationResult(
            vm=vm,
            uuid=uuid,
            action="stop",
            message=(
                f"{warning}The guest is still {state} (shutting down) after {GRACEFUL_STOP_S:.0f}s. "
                "Retry in about 15s, once vm_status shows stopped, "
                "or call vm_stop with force=true to power it off immediately (unsaved work is lost)."
            ),
            ip_address=await self._usable_ip(uuid),
            ok=False,
        )

    async def _require_running(self, vm: str, action: str) -> None:
        """Say plainly when a power action needs a running VM and this one is not."""

        try:
            state = (await self.state(vm)).strip().lower()
        except Exception:
            return
        if state == "stopped":
            label = await self._display_name(vm)
            raise RuntimeError(f"{label} is stopped, so it cannot {action}. Start it with vm_start first.")
        if state in {"suspended", "paused"} and action in {"pause", "restart"}:
            label = await self._display_name(vm)
            raise RuntimeError(f"{label} is {state}, so it cannot {action}. Continue it with vm_resume first.")
        if state == "suspended" and action == "suspend":
            return
        if state == "stopping" or (state == "running" and await self.stopping_note(vm)):
            raise RuntimeError(await self._stopping_message(vm))

    async def suspend(self, vm: str) -> VmOperationResult:
        await self._require_running(vm, "suspend")
        return await self._power(vm, "suspend")

    async def resume(self, vm: str) -> VmOperationResult:
        state = (await self.state(vm)).strip().lower()
        uuid = await self._vms.resolve(vm)
        label = await self._display_name(vm)
        ip_address = await self._usable_ip(uuid)
        if state == "running":
            return VmOperationResult(
                vm=vm,
                uuid=uuid,
                action="resume",
                message=f"{label} is already running.",
                ip_address=ip_address,
                ok=True,
            )
        if state == "stopped":
            raise RuntimeError(f"{label} is stopped. vm_resume continues a paused or suspended VM; use vm_start.")
        return await self._power(vm, "resume")

    async def restart(self, vm: str) -> VmOperationResult:
        await self._require_running(vm, "restart")
        reason = await self._restart_too_early(vm)
        if reason:
            raise RuntimeError(reason)
        try:
            result = await self._power(vm, "restart")
        except PrlTimeoutError:
            # prlctl restart waits for the guest to come back and can outlast its budget
            # (a graceful restart with nobody signed in often does). The restart itself is
            # usually under way, so report the real state instead of a bare timeout.
            uuid = await self._vms.resolve(vm)
            try:
                state = (await self.state(uuid)).strip().lower()
            except Exception:
                state = ""
            if state not in {"running", "starting", "restarting", "stopping"}:
                raise
            label = await self._display_name(vm)
            result = VmOperationResult(
                vm=vm, uuid=uuid, action="restart",
                message=(f"Parallels did not confirm the restart within {self._timeout:.0f}s; {label} is {state}. "
                         "Call vm_wait_ready before using it."),
                ip_address=None, ok=True,
            )
        self._clear_install(result.uuid)
        sessions = getattr(self._guest, "_sessions", None)
        if isinstance(sessions, dict):
            sessions.pop(result.uuid, None)
        return result

    async def _restart_too_early(self, vm: str) -> str | None:
        """A restart in the first seconds of boot hangs in prlctl. Say so instead."""

        try:
            state = (await self.state(vm)).strip().lower()
        except Exception:
            return None
        if state in {"starting", "resuming", "restarting", "stopping", "suspending"}:
            return (
                f"The guest is still booting (it is {state}). Call vm_wait_ready, then wait about "
                f"{RESTART_MIN_UPTIME_S}s more before retrying vm_restart."
            )
        if state != "running":
            return None
        execute = getattr(self._guest, "execute", None)
        if execute is None:
            return None
        family = "linux"
        os_family = getattr(self._vms, "os_family", None)
        if os_family is not None:
            try:
                family = await os_family(vm)
            except Exception:
                family = "linux"
        from .vm import boot_uptime_script

        script = boot_uptime_script(family) or "cut -d. -f1 /proc/uptime"
        try:
            if family == "windows" and hasattr(self._guest, "run_shell"):
                result = await self._guest.run_shell(vm, script, admin=True, timeout=5, retries=0)
            else:
                result = await execute(
                    vm, ["sh", "-c", script], admin=True, timeout=5, retries=0, bypass_tools_install=True
                )
        except Exception:
            return _NOT_ANSWERING
        if not getattr(result, "ok", False):
            return _NOT_ANSWERING
        uptime = parse_boot_uptime(getattr(result, "stdout", "") or "")
        if uptime is not None and uptime < RESTART_MIN_UPTIME_S:
            wait = RESTART_MIN_UPTIME_S - uptime + 2
            return (
                f"The guest is still booting (it started {uptime}s ago). Wait about {wait}s, then retry "
                f"vm_restart (a restart in the first {RESTART_MIN_UPTIME_S}s of boot can hang in Parallels)."
            )
        return None

    async def pause(self, vm: str) -> VmOperationResult:
        await self._require_running(vm, "pause")
        return await self._power(vm, "pause")

    async def state(self, vm: str) -> str:
        return (await self._vms.status(vm)).status

    async def ensure_running(self, vm: str) -> VmOperationResult:
        """Start a stopped VM or resume a suspended/paused one; no-op if running."""

        state = (await self.state(vm)).lower()
        if state == "running":
            uuid = await self._vms.resolve(vm)
            return VmOperationResult(
                vm=vm,
                uuid=uuid,
                action="none",
                message="already running",
                ip_address=await self._usable_ip(uuid),
                ok=True,
            )
        if state in {"suspended", "paused"}:
            return await self.resume(vm)
        return await self.start(vm)

    async def _usable_ip(self, vm: str) -> str | None:
        try:
            status = await self._vms.status(vm)
        except Exception:
            return None
        addresses = [str(ip) for ip in (getattr(status, "ip_addresses", None) or [])]
        single = getattr(status, "ip_address", None)
        if single:
            addresses.append(str(single))
        return usable_ipv4(addresses)

    async def _display_name(self, vm: str) -> str:
        try:
            status = await self._vms.status(vm)
        except Exception:
            return vm
        name = getattr(status, "name", None)
        return str(name) if name else vm

    async def wait_ready(
        self,
        vm: str,
        *,
        timeout: float = 300.0,
        poll_interval: float = 5.0,
        until_ip: bool = False,
    ) -> VmOperationResult:
        """Wait until Parallels Tools runs a command.

        ``until_ip`` keeps waiting, on the same deadline, until the guest also has a
        usable IPv4 address. Link-local and IPv6 addresses do not count.
        """

        if timeout <= 0 or poll_interval <= 0:
            raise ValueError("timeout and poll_interval must be greater than zero")

        label = await self._display_name(vm)
        try:
            state_now = (await self.state(vm)).strip().lower()
        except Exception:
            state_now = ""
        # This wait does not start or resume the VM. A stopped, paused, or suspended
        # guest cannot answer, so say so immediately instead of polling until the deadline.
        if state_now in {"stopped", "paused", "suspended"}:
            raise PrlTimeoutError(not_running_message(label, state_now))

        loop = asyncio.get_running_loop()
        started = loop.time()
        deadline = started + timeout
        token = "vmbridge-" + secrets.token_hex(4)

        probe_commands: list[list[str]] = []
        try:
            status = await self._vms.status(vm)
            probe_commands = ready_probe_commands(getattr(status, "os", "") or "", token)
        except Exception:
            pass

        if not probe_commands:
            probe_commands = [
                *ready_probe_commands("windows", token),
                *ready_probe_commands("linux", token),
            ]

        answered: GuestExecResult | None = None
        tools_answered = False
        installing = False
        while loop.time() < deadline:
            remaining = deadline - loop.time()
            probe_timeout = min(15.0, remaining)
            if answered is None:
                for probe_cmd in probe_commands:
                    try:
                        result = await self._guest.execute(
                            vm,
                            probe_cmd,
                            timeout=probe_timeout,
                            bypass_tools_install=True,
                        )
                    except (PrlError, GuestSessionError):
                        # Booting: Parallels Tools (and so the session lookup) is not answering yet.
                        result = None
                    except RuntimeError as exc:
                        text = str(exc)
                        if TOOLS_INSTALLING_MESSAGE in text:
                            installing = True
                            result = None
                        elif "not running" in text:
                            raise
                        else:
                            raise
                    else:
                        # The guest ran something. That is not readiness by itself:
                        # the token and a numeric uptime line still have to match.
                        tools_answered = True
                    if result and result.ok and guest_booted(result.stdout, token):
                        uptime, boot_id = parse_probe_boot(result.stdout, token)
                        # The Windows probe prints "1", not this boot's uptime.
                        if boot_id is None and uptime == 1:
                            uptime = None
                        observe = getattr(self._guest, "observe_boot", None)
                        if observe is not None:
                            observe(result.uuid, uptime=uptime, boot_id=boot_id)
                        pending = False
                        ask = getattr(self._guest, "tools_install_pending", None)
                        if ask is not None:
                            pending = bool(ask(result.uuid))
                        settled = True
                        ask_settled = getattr(self._guest, "install_settled", None)
                        if ask_settled is not None:
                            settled = bool(ask_settled(result.uuid))
                        if pending and not settled:
                            # Old Tools can still answer for the first half-minute of a reinstall.
                            installing = True
                            answered = None
                        else:
                            answered = result
                            if pending:
                                clearer = getattr(self._guest, "clear_tools_install", None)
                                if clearer is not None:
                                    clearer(result.uuid)
                        break
            if answered is not None:
                ip_address = await self._usable_ip(vm) if until_ip else None
                if not until_ip or ip_address:
                    message = f"Guest answered in {loop.time() - started:.1f}s"
                    if ip_address:
                        message += f". Address {ip_address}"
                    return VmOperationResult(
                        vm=vm,
                        uuid=answered.uuid,
                        action="wait_ready",
                        message=message,
                        ip_address=ip_address,
                    )
            await asyncio.sleep(min(poll_interval, max(0.0, deadline - loop.time())))

        try:
            state = await self.state(vm)
        except Exception:
            state = "unknown"
        shown = (state or "").strip().lower() or "unknown"
        if installing and answered is None:
            ahead = await isolation_before_tools_hint_for(self._vms, vm)
            if ahead is not None:
                raise PrlTimeoutError(ahead)
            raise PrlTimeoutError(
                f"Guest {label!r} did not answer within {timeout:.1f}s because Parallels Tools is being installed. "
                "Call vm_wait_ready again. vm_status can keep saying installed during a reinstall."
            )
        # "Run vm_install_tools" is a Tools-missing hint. Isolation outranks it.
        if answered is None and not tools_answered and shown == "running":
            ahead = await isolation_before_tools_hint_for(self._vms, vm)
            if ahead is not None:
                raise PrlTimeoutError(ahead)
        if answered is not None and until_ip:
            shown = (state or "").strip().lower() or "unknown"
            raise PrlTimeoutError(
                f"Guest {label!r} answers commands but has no usable IPv4 address after {timeout:.1f}s "
                f"(link-local 169.254.x.x and IPv6 do not count). Parallels reports it as {shown}."
            )
        raise PrlTimeoutError(ready_timeout_message(label, timeout, state, tools_answered=tools_answered))
