"""Command execution inside a Parallels guest."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
import re
import shlex
import time
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict

from .audit import ActivityLog
from .prl import CommandResult, run_prlctl
from .vm import VmService


Runner = Callable[..., Awaitable[CommandResult]]
Shell = Literal["auto", "sh", "bash", "zsh", "powershell", "cmd"]
DEFAULT_TIMEOUT = 300.0
MAX_OUTPUT_CHARS = 8_000
# prlctl exec fails when many calls hit one guest at once. Two at a time is enough
# for a session lookup plus a command, and it keeps a burst from tripping Tools.
EXEC_CONCURRENCY = 2
TOOLS_INSTALLING_MESSAGE = "Parallels Tools is being installed; wait for vm_wait_ready."
TOOLS_MISSING_MESSAGE = "Parallels Tools is not installed; use vm_install_tools."
# Parallels refuses every guest exec on an isolated VM with "Unable to open new session".
ISOLATED_MESSAGE = (
    "The VM is isolated from the Mac (vm_configure isolate=true). VMBridge refuses guest commands while isolation "
    "is on, including before a restart, so vm_run, vm_exec and the file tools cannot work. Screen tools "
    "(vm_screenshot, vm_click, vm_type, vm_key) still work. To run commands, turn isolation off with "
    "vm_configure(isolate=false)."
)
# Status hints (agent_status) use this shorter form. Command refusals use ISOLATED_MESSAGE.
ISOLATED_STATUS_HINT = (
    "This VM is isolated from the Mac. vm_run, vm_exec and the file tools are refused until "
    "vm_configure(isolate=false). Screen tools still work."
)
ISOLATION_UNVERIFIED_MESSAGE = (
    "VMBridge could not verify whether this VM is isolated (the VM config could not be read). Guest commands are "
    "refused until isolation can be verified. Check that Parallels reports the VM home folder and that "
    "config.pvs is readable, or turn isolation off with vm_configure(isolate=false) if you know it is off."
)
SESSION_UNAVAILABLE_HINT = (
    "Parallels Tools in the guest is not taking commands yet. A snapshot revert, restart or resume restarts the "
    "guest session, and Tools can take a minute to answer again. Call vm_wait_ready, then retry."
)
SESSION_REPAIRED_NOTE = (
    "Parallels was still blocking commands after the snapshot revert, so VMBridge turned VM isolation off again "
    "(it's off in this VM's settings) and reran the command."
)
ISOLATION_REAPPLY_FAILED_NOTE = (
    "Parallels still treated the VM as isolated (usually right after a snapshot revert), and setting isolation "
    "off again failed: {detail}"
)
# After a revert that undoes isolation, Parallels can keep refusing exec although the
# VM's config says it is not isolated. Setting isolation off again fixes it within
# seconds. Re-apply at most this often per VM, and wait at most this long for Tools.
# The whole recovery (the set call plus the wait for Tools) is charged against the
# calling tool's time left and never takes longer than SESSION_RECOVERY_S.
ISOLATION_REAPPLY_EVERY_S = 60.0
SESSION_RECOVERY_S = 15.0
ISOLATION_SET_TIMEOUT_S = 10.0
# prlctl exits with this code when it refuses a guest exec ("Unable to open new session").
PRLCTL_SESSION_REFUSED_RC = 255
# Linux keeps the old prltoolsd up for about 20–35s, then the installer reboots.
# A successful exec in that window is the old Tools, not a finished install.
INSTALLER_WINDOW_S = 40.0

# Parallels Tools exec fails intermittently (~5-10% of rapid back-to-back calls on
# PD 27) with "PrlJob_GetResult/GetRetCode: Invalid argument", exit status 255 and
# nothing on stdout. Measured on an Ubuntu guest: in every such failure the guest
# command had NOT run, so those are safe to retry. Only prlctl's own messages are
# matched — never phrases a user's command could print — so a failing command is
# never re-run.
TRANSIENT_PARALLELS_PATTERNS = (
    "prljob_getresult: invalid argument",
    "prljob_getretcode: invalid argument",
    "failed to connect to parallels tools",
    "the virtual machine is not ready",
    "prl_err_disp_connection_lost",
)


def is_transient_exec_failure(returncode: int, stdout: str, stderr: str) -> bool:
    """A prlctl-level failure (before the guest command ran) worth retrying."""

    if returncode == 0 or stdout.strip():
        return False
    from .prl import transient_error

    if transient_error(stderr):
        return True
    text = stderr.strip().lower()
    return any(pattern in text for pattern in TRANSIENT_PARALLELS_PATTERNS)



def to_guest_path(
    host_path: Path | str,
    *,
    host_home: Path | None = None,
    guest_home: str | None = None,
    is_windows: bool = True,
) -> str:
    """Map a host path under the shared home folder to a guest path (UNC on Windows, /media/psf on Linux)."""

    home = (host_home or Path.home()).expanduser().resolve()
    path = Path(host_path).expanduser().resolve()
    try:
        relative = path.relative_to(home)
    except ValueError as exc:
        raise ValueError(f"{path} is outside the shared host home {home}") from exc

    if is_windows:
        base = (guest_home or r"\\Mac\Home").rstrip("\\")
        return base + "\\" + "\\".join(relative.parts)
    else:
        base = (guest_home or "/media/psf/Home").rstrip("/")
        return base + "/" + "/".join(relative.parts)


class GuestSessionError(RuntimeError):
    """The guest's signed-in user could not be determined."""


def session_unavailable(text: str | None) -> bool:
    """prlctl's "Unable to open new session": Tools refused the exec before anything ran."""

    return "unable to open new session" in (text or "").lower()


def parallels_refused_guest_exec(returncode: int, stdout: str, stderr: str) -> bool:
    """Parallels rejected guest exec before the command ran (session, busy, or similar)."""

    if session_refused(returncode, stdout, stderr):
        return True
    if returncode == PRLCTL_SESSION_REFUSED_RC and not (stdout or "").strip():
        return True
    from .prl import transient_error

    return transient_error(f"{stderr}\n{stdout}")


def session_refused(returncode: int, stdout: str, stderr: str) -> bool:
    """prlctl itself refused the exec with "Unable to open new session" (exit 255, nothing ran).

    Stricter than :func:`session_unavailable` because it decides whether a user's
    command is run again: the exit code must be 255 (prlctl's code for this) and
    the whole stderr has to be prlctl's message.
    """

    if returncode != PRLCTL_SESSION_REFUSED_RC or (stdout or "").strip():
        return False
    return (stderr or "").strip().lower().startswith("unable to open new session in this virtual machine")


APT_LOCK_PATTERNS = (
    "could not get lock /var/lib/dpkg/lock",
    "could not get lock /var/lib/apt/lists/lock",
    "could not get lock /var/cache/apt/archives/lock",
    "unable to acquire the dpkg frontend lock",
    "unable to lock directory /var/lib/apt/lists",
    "waiting for cache lock",
)
APT_LOCK_HINT = (
    "Another package manager holds the apt/dpkg lock. On Ubuntu this is usually the automatic updater "
    "(unattended-upgrades), which runs for a few minutes after the first boot or sign-in. Wait a minute and "
    "retry, or wait for it with: while pgrep -x unattended-upgr >/dev/null; do sleep 5; done"
)


def apt_lock_hint(*texts: str | None) -> str | None:
    """APT_LOCK_HINT when command output shows apt or dpkg waiting on, or failing to get, its lock."""

    text = "\n".join(t or "" for t in texts).lower()
    return APT_LOCK_HINT if any(pattern in text for pattern in APT_LOCK_PATTERNS) else None


REVERT_NOTE = (
    "A revert restarts the guest session: wait for Parallels Tools (vm_wait_ready) before vm_run or vm_exec. "
    "Settings changed after the snapshot was taken, such as vm_configure isolate or shared_clipboard, are back "
    "to how they were in the snapshot; apply them again if you still need them."
)
REVERT_ISOLATED_NOTE = (
    "This snapshot has the VM isolated from the Mac. VMBridge refuses guest commands while isolation is on until "
    "you call vm_configure(isolate=false) (including before a restart; only screen tools work)."
)
ISOLATE_ON_NOTE = (
    "VMBridge will refuse guest commands while isolation is on (vm_run, vm_exec and the file tools), including "
    "before Parallels enforces that on the next restart. Screen tools still work. Turn isolation off with "
    "isolate=false to run commands."
)


_ISOLATED_RE = re.compile(r"<IsolatedVm>\s*([01])\s*</IsolatedVm>")


def _isolation_state(home_path: str | None) -> str:
    """Return isolated, off, or unverified from config.pvs (not the 20s session cache)."""

    if not home_path:
        return "unverified"
    try:
        text = (Path(home_path).expanduser() / "config.pvs").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return "unverified"
    match = _ISOLATED_RE.search(text)
    return "isolated" if match and match.group(1) == "1" else "off"


def isolation_setting(home_path: str | None) -> bool | None:
    """The VM's saved isolation setting from <home>/config.pvs (None when it cannot be read).

    prlctl list -i does not report isolation; config.pvs is the only place it shows.
    Used by post-revert recovery: None means do not guess isolation off or on.
    """

    state = _isolation_state(home_path)
    if state == "isolated":
        return True
    if state == "off":
        return False
    return None


async def refuse_guest_exec_if_isolated(
    vms: VmService,
    uuid: str,
    *,
    home_path: str | None = None,
    status_loaded: bool = False,
) -> None:
    """Refuse guest exec when config.pvs says the VM is isolated or isolation cannot be verified.

    When ``status_loaded`` is false, ``home_path`` is taken from one ``vms.status`` call.
    Post-revert ``recover_session`` does not use this helper; it only repairs when isolation reads off.
    """

    path = home_path
    if not status_loaded:
        try:
            detail = await vms.status(uuid)
            path = detail.home_path
        except Exception as exc:
            raise RuntimeError(ISOLATION_UNVERIFIED_MESSAGE) from exc
    state = _isolation_state(path)
    if state == "isolated":
        raise RuntimeError(ISOLATED_MESSAGE)
    if state == "unverified":
        raise RuntimeError(ISOLATION_UNVERIFIED_MESSAGE)


async def status_for_guest_exec(vms: VmService, uuid: str) -> Any:
    """Load VM status for a guest command, or refuse when isolation cannot be verified.

    A failed ``status()`` and an unreadable ``config.pvs`` both raise
    ``ISOLATION_UNVERIFIED_MESSAGE`` before Tools or other guest preconditions.
    """

    try:
        detail = await vms.status(uuid)
    except Exception as exc:
        raise RuntimeError(ISOLATION_UNVERIFIED_MESSAGE) from exc
    await refuse_guest_exec_if_isolated(
        vms, uuid, home_path=getattr(detail, "home_path", None), status_loaded=True
    )
    return detail


def isolation_before_tools_hint(
    home_path: str | None,
    *,
    status_failed: bool = False,
    isolated_message: str = ISOLATED_MESSAGE,
) -> str | None:
    """Text that outranks a Tools-missing or Tools-installing hint.

    None means isolation is off, so the Tools hint is the right one. A failed
    ``status()`` and an unreadable ``config.pvs`` (a missing home counts: the
    config could not be read) are unverified and yield
    ``ISOLATION_UNVERIFIED_MESSAGE``. Confirmed isolation yields
    ``isolated_message``.
    """

    state = "unverified" if status_failed else _isolation_state(home_path)
    if state == "isolated":
        return isolated_message
    if state == "unverified":
        return ISOLATION_UNVERIFIED_MESSAGE
    if state == "off":
        return None
    raise AssertionError(f"unexpected isolation state {state!r}")


async def isolation_before_tools_hint_for(
    vms: VmService,
    uuid: str,
    *,
    isolated_message: str = ISOLATED_MESSAGE,
) -> str | None:
    """Load VM status, then apply :func:`isolation_before_tools_hint`.

    A failed ``status()`` is unverified, before any Tools hint.
    """

    try:
        detail = await vms.status(uuid)
    except AssertionError:
        raise
    except Exception:
        return isolation_before_tools_hint(None, status_failed=True, isolated_message=isolated_message)
    return isolation_before_tools_hint(getattr(detail, "home_path", None), isolated_message=isolated_message)


class GuestExecResult(BaseModel):
    """Bounded result of one guest command."""

    model_config = ConfigDict(extra="forbid")

    vm: str
    uuid: str
    command: list[str]
    returncode: int
    ok: bool
    stdout: str
    stderr: str
    stdout_truncated: bool = False
    stderr_truncated: bool = False
    ran_as: str | None = None
    note: str | None = None


def _bounded(value: str, limit: int = MAX_OUTPUT_CHARS) -> tuple[str, bool]:
    value = value.strip()
    if len(value) <= limit:
        return value, False
    return value[-limit:], True


_PS_SINGLE_QUOTES = ("'", "\u2018", "\u2019", "\u201a", "\u201b")


def ps_quote(value: str) -> str:
    """Quote a string as a PowerShell single-quoted literal.

    PowerShell treats the typographic quotes U+2018-U+201B as single quotes too,
    so each is doubled like ASCII ' (otherwise "Alex’s file" ends the literal).
    """

    for quote in _PS_SINGLE_QUOTES:
        value = value.replace(quote, quote * 2)
    return "'" + value + "'"


def _no_cmd_break(value: str, label: str) -> None:
    """cmd.exe treats CR, LF and NUL as command separators. They cannot be quoted."""

    if any(ch in value for ch in "\r\n\x00"):
        raise ValueError(f"{label} cannot contain line breaks or null bytes")


def shell_argv(
    script: str,
    *,
    family: str,
    shell: Shell = "auto",
    cwd: str | None = None,
    env: dict[str, str] | None = None,
) -> list[str]:
    """Wrap a shell script for the guest's shell, with optional cwd and env."""

    if shell == "auto":
        shell = "powershell" if family == "windows" else "zsh" if family == "macos" else "bash"
    env = env or {}
    for key in env:
        if not key.replace("_", "").isalnum() or key[0].isdigit():
            raise ValueError(f"invalid environment variable name {key!r}")

    if shell == "powershell":
        prefix = "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; $ProgressPreference = 'SilentlyContinue'; "
        prefix += "".join(f"$env:{key} = {ps_quote(value)}; " for key, value in env.items())
        if cwd:
            prefix += f"Set-Location -LiteralPath {ps_quote(cwd)}; "
        return [
            "powershell.exe",
            "-NoLogo",
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-Command",
            prefix + script,
        ]
    if shell == "cmd":
        # cwd and env used to be interpolated into `cmd /c` inside double quotes.
        # A quote or `%` in either value closed that quoting and `&` then ran a
        # second command. PowerShell already has a tested literal quote, so the
        # values are applied there and the script is one argument of cmd.exe.
        for key, value in env.items():
            _no_cmd_break(value, f"environment value {key}")
        if cwd:
            _no_cmd_break(cwd, "working directory")
        prefix = "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; $ProgressPreference = 'SilentlyContinue'; "
        prefix += "".join(f"$env:{key} = {ps_quote(value)}; " for key, value in env.items())
        if cwd:
            prefix += f"Set-Location -LiteralPath {ps_quote(cwd)}; "
        prefix += f"& cmd.exe /d /v:off /s /c {ps_quote(script)}"
        return [
            "powershell.exe",
            "-NoLogo",
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-Command",
            prefix,
        ]

    lines = [f"export {key}={shlex.quote(value)}" for key, value in env.items()]
    if cwd:
        lines.append(f"cd -- {shlex.quote(cwd)} || exit 1")
    body = "\n".join([*lines, script]) if lines else script
    if shell == "bash":
        return ["/bin/bash", "-lc", body]
    if shell == "zsh":
        return ["/bin/zsh", "-lc", body]
    return ["/bin/sh", "-c", body]


# Run as root inside a Linux guest; prints who is signed in to the local desktop.
LINUX_SESSION_SCRIPT = r"""
found=""
for id in $(loginctl list-sessions --no-legend 2>/dev/null | awk '{print $1}'); do
  props=$(loginctl show-session "$id" -p Name -p User -p Type -p Active -p Remote -p Class -p Display -p LockedHint 2>/dev/null)
  name=$(printf '%s\n' "$props" | sed -n 's/^Name=//p'); uid=$(printf '%s\n' "$props" | sed -n 's/^User=//p')
  type=$(printf '%s\n' "$props" | sed -n 's/^Type=//p'); active=$(printf '%s\n' "$props" | sed -n 's/^Active=//p')
  remote=$(printf '%s\n' "$props" | sed -n 's/^Remote=//p'); class=$(printf '%s\n' "$props" | sed -n 's/^Class=//p')
  disp=$(printf '%s\n' "$props" | sed -n 's/^Display=//p'); locked=$(printf '%s\n' "$props" | sed -n 's/^LockedHint=//p')
  case "$type" in wayland|x11|mir) ;; *) continue;; esac
  [ "$class" = "user" ] || continue
  [ "$remote" = "yes" ] && continue
  found="$name $uid $type ${disp:--} $active ${locked:-no}"
  [ "$active" = "yes" ] && break
done
if [ -n "$found" ]; then
  set -- $found
  home=$(getent passwd "$1" | cut -d: -f6)
  way="-"; [ -S "/run/user/$2/wayland-0" ] && way="wayland-0"
  printf 'session %s %s %s %s %s %s %s\n' "$1" "$2" "${home:-/}" "$3" "$4" "$way" "$6"
else
  u=$(getent passwd | awk -F: '$3>=1000 && $3<60000 && $7 !~ /(nologin|false)$/ {print $1" "$3" "$6; exit}')
  [ -n "$u" ] && printf 'nosession %s\n' "$u" || echo none
fi
"""

MACOS_SESSION_SCRIPT = r"""
u=$(stat -f '%Su' /dev/console 2>/dev/null)
if [ -n "$u" ] && [ "$u" != "root" ] && [ "$u" != "_mbsetupuser" ]; then
  printf 'session %s %s %s aqua - -\n' "$u" "$(id -u "$u")" "$(dscl . -read "/Users/$u" NFSHomeDirectory 2>/dev/null | awk '{print $2}')"
else
  u=$(dscl . -list /Users UniqueID 2>/dev/null | awk '$2>=501 && $2<1000 {print $1; exit}')
  [ -n "$u" ] && printf 'nosession %s %s %s\n' "$u" "$(id -u "$u")" "/Users/$u" || echo none
fi
"""


@dataclass(frozen=True, slots=True)
class GuestSession:
    """The account signed in to the guest's desktop (or the best fallback)."""

    user: str
    uid: int
    home: str
    signed_in: bool
    session_type: str = "-"
    x_display: str | None = None
    wayland_display: str | None = None
    locked: bool = False


def parse_session(output: str) -> GuestSession | None:
    for line in output.splitlines():
        parts = line.split()
        if not parts or parts[0] not in {"session", "nosession"}:
            continue
        try:
            if parts[0] == "session" and len(parts) >= 7:
                return GuestSession(
                    user=parts[1],
                    uid=int(parts[2]),
                    home=parts[3],
                    signed_in=True,
                    session_type=parts[4],
                    x_display=None if parts[5] == "-" else parts[5],
                    wayland_display=None if parts[6] == "-" else parts[6],
                    locked=len(parts) > 7 and parts[7] == "yes",
                )
            if parts[0] == "nosession" and len(parts) >= 4:
                return GuestSession(user=parts[1], uid=int(parts[2]), home=parts[3], signed_in=False)
        except ValueError:
            return None
    return None


def user_wrapper(session: GuestSession, family: str) -> list[str]:
    """argv prefix that runs the rest as ``session.user`` with a desktop-ish environment."""

    if family == "macos":
        return ["launchctl", "asuser", str(session.uid), "sudo", "-n", "-H", "-u", session.user, "--"]
    env = [
        f"HOME={session.home}",
        f"USER={session.user}",
        f"LOGNAME={session.user}",
        "SHELL=/bin/bash",
        "PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin:/snap/bin",
        "LANG=C.UTF-8",
        f"XDG_RUNTIME_DIR=/run/user/{session.uid}",
        f"DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/{session.uid}/bus",
    ]
    if session.wayland_display:
        env.append(f"WAYLAND_DISPLAY={session.wayland_display}")
        env.append("XDG_SESSION_TYPE=wayland")
    if session.x_display or session.signed_in:
        env.append(f"DISPLAY={session.x_display or ':0'}")
    return ["runuser", "-u", session.user, "--", "env", "-i", *env]


ROOT_ENV = ["env", "HOME=/root", "PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin:/snap/bin", "LANG=C.UTF-8"]


class GuestService:
    """Run commands inside guest operating systems with transient error resilience."""

    def __init__(
        self,
        vms: VmService,
        runner: Runner = run_prlctl,
        *,
        timeout: float = DEFAULT_TIMEOUT,
        activity: ActivityLog | None = None,
    ) -> None:
        self._vms = vms
        self._runner = runner
        self._timeout = timeout
        # Where a repair that changes VM state (setting isolation off again) is recorded.
        self._activity = activity
        self._sessions: dict[str, tuple[float, GuestSession | None]] = {}
        self._exec_limit: dict[str, asyncio.Semaphore] = {}
        # vm_install_tools sets this. prlctl keeps reporting state=installed during a
        # reinstall, so the GuestTools state alone never explains a failed exec.
        self._installing_until: dict[str, float] = {}
        # uuid -> {started, boot_uptime, boot_id, settled}
        self._install_watch: dict[str, dict[str, Any]] = {}
        # uuid -> when isolation was last applied again to clear a stale isolated state.
        self._isolation_reapplied: dict[str, float] = {}
        # uuid -> a note for the next result, after such a repair.
        self._repair_notes: dict[str, str] = {}
        self.session_recovery_s = SESSION_RECOVERY_S

    def _slots(self, uuid: str) -> asyncio.Semaphore:
        sem = self._exec_limit.get(uuid)
        if sem is None:
            sem = asyncio.Semaphore(EXEC_CONCURRENCY)
            self._exec_limit[uuid] = sem
        return sem

    def note_tools_install(
        self,
        uuid: str,
        *,
        seconds: float = 900.0,
        boot_uptime: int | None = None,
        boot_id: str | None = None,
    ) -> None:
        """Remember that Tools is being installed, even if prlctl still says installed.

        ``boot_uptime`` and ``boot_id`` are the guest's boot at the moment the
        install starts. A later sample that is a new boot, or Tools still
        answering after the installer window, is what clears the flag.
        """

        self._installing_until[uuid] = time.monotonic() + max(1.0, float(seconds))
        self._install_watch[uuid] = {
            "started": time.monotonic(),
            "boot_uptime": boot_uptime,
            "boot_id": (boot_id or "").strip().lower() or None,
            "settled": False,
        }

    def clear_tools_install(self, uuid: str) -> None:
        self._installing_until.pop(uuid, None)
        self._install_watch.pop(uuid, None)

    def install_settled(self, uuid: str) -> bool:
        """True when no install is in progress, or this one has rebooted or aged out."""

        watch = self._install_watch.get(uuid)
        if watch is None:
            return not self._tools_installing(uuid)
        return bool(watch.get("settled"))

    def observe_boot(self, uuid: str, *, uptime: int | None = None, boot_id: str | None = None) -> None:
        """Note a boot sample. A new boot, or the installer window elapsing, settles the install."""

        watch = self._install_watch.get(uuid)
        if watch is None or watch.get("settled") or not self._tools_installing(uuid):
            return
        boot_id = (boot_id or "").strip().lower() or None
        base_id = watch.get("boot_id")
        base_up = watch.get("boot_uptime")
        if boot_id and base_id and boot_id != base_id:
            watch["settled"] = True
            watch["boot_id"] = boot_id
            if uptime is not None:
                watch["boot_uptime"] = uptime
            return
        if uptime is not None and base_up is not None and uptime + 1 < base_up:
            watch["settled"] = True
            watch["boot_uptime"] = uptime
            if boot_id:
                watch["boot_id"] = boot_id
            return
        if uptime is not None and base_up is None:
            watch["boot_uptime"] = uptime
        if boot_id and not base_id:
            watch["boot_id"] = boot_id
        if time.monotonic() - float(watch["started"]) >= INSTALLER_WINDOW_S:
            watch["settled"] = True

    def _note_exec_success(self, uuid: str) -> None:
        """A successful exec. Do not clear an install until it has settled."""

        if not self._tools_installing(uuid):
            return
        watch = self._install_watch.get(uuid)
        if watch is None:
            return
        if not watch.get("settled") and time.monotonic() - float(watch["started"]) >= INSTALLER_WINDOW_S:
            watch["settled"] = True
        if watch.get("settled"):
            self.clear_tools_install(uuid)

    def tools_install_pending(self, uuid: str) -> bool:
        """True while a Tools install we started has not been shown to be over."""

        return self._tools_installing(uuid)

    async def _raise_tools_or_isolation(self, uuid: str, tools_message: str) -> None:
        """Raise isolation text when it outranks ``tools_message``, else the Tools hint.

        Order: isolated, then unverified (a status() failure or unreadable
        config.pvs), and only then the Tools-missing or Tools-installing message.
        """

        ahead = await isolation_before_tools_hint_for(self._vms, uuid)
        raise RuntimeError(ahead or tools_message)

    def _tools_installing(self, uuid: str) -> bool:
        until = self._installing_until.get(uuid)
        if until is None:
            return False
        if time.monotonic() > until:
            self._installing_until.pop(uuid, None)
            return False
        return True

    async def _require_commandable(self, uuid: str, *, bypass_tools_install: bool = False) -> None:
        """Refuse exec while the guest is not running.

        A paused guest accepts the exec and then sits until the timeout. Say why
        immediately, the same way a screenshot does. A Tools install is not refused
        here: the exec is attempted, and "Unable to open new session" is rewritten
        only while an install is in progress. ``bypass_tools_install`` is the
        readiness probe, which has to try even when Parallels still says installing.
        """

        try:
            summaries = await self._vms.list_vms()
        except Exception:
            return
        summary = next((item for item in summaries if item.uuid == uuid), None)
        state = (summary.status if summary else "").strip().lower() or "unknown"
        if state != "running":
            action = "vm_resume" if state in {"paused", "suspended"} else "vm_start"
            raise RuntimeError(
                f"The VM is not running (it is {state}). Start or resume it first with {action}."
            )
        if bypass_tools_install:
            return
        try:
            detail = await self._vms.status(uuid)
        except Exception as exc:
            raise RuntimeError(ISOLATION_UNVERIFIED_MESSAGE) from exc
        tools = (detail.guest_tools_state or "").strip().lower().replace(" ", "_")
        # An unreadable config.pvs makes prlctl report Tools as missing. Say that
        # isolation could not be verified before any Tools message. Installed or
        # outdated Tools skip this, so those paths keep their own isolation check.
        if tools not in {"installed", "outdated"}:
            await refuse_guest_exec_if_isolated(
                self._vms, uuid, home_path=detail.home_path, status_loaded=True
            )
        if tools == "installing":
            raise RuntimeError(TOOLS_INSTALLING_MESSAGE)
        if tools in {"not_installed", "missing"}:
            raise RuntimeError(TOOLS_MISSING_MESSAGE)

    def _install_blocked(self, uuid: str, text: str) -> bool:
        return self._tools_installing(uuid) and "unable to open new session" in (text or "").lower()

    async def _tools_missing(self, uuid: str, text: str) -> bool:
        """A session error on a guest that does not have Parallels Tools."""

        if "unable to open new session" not in (text or "").lower():
            return False
        if self._tools_installing(uuid):
            return False
        try:
            detail = await self._vms.status(uuid)
        except Exception:
            return True
        tools = (detail.guest_tools_state or "").strip().lower().replace(" ", "_")
        return tools not in {"installed", "outdated", "installing"}

    async def recover_session(
        self, uuid: str, text: str, *, budget_s: float | None = None, wait: bool = True
    ) -> bool:
        """Handle "Unable to open new session" on a running guest whose Tools is installed.

        Returns True when Tools answers again, so the caller can retry. Raises
        ISOLATED_MESSAGE when the VM is isolated (Parallels refuses exec by design).
        When the VM's settings say it is not isolated, the refusal is the stale state
        a snapshot revert can leave: isolation is set off again (rate limited) and,
        with ``wait``, Tools is polled with backoff. ``budget_s`` bounds the whole
        recovery, the set call included, so callers charge it against their time left.
        The setting is read again right before the set, so isolation turned on in
        between is never switched off. The reapply goes to the activity log, and a
        failed set is reported in the next result's note (or error). Returns False otherwise.
        """

        if not session_unavailable(text) or self._tools_installing(uuid):
            return False
        loop = asyncio.get_running_loop()
        budget = self.session_recovery_s if budget_s is None else min(self.session_recovery_s, max(0.0, float(budget_s)))
        deadline = loop.time() + budget
        try:
            detail = await self._vms.status(uuid)
        except Exception:
            return False
        tools = (detail.guest_tools_state or "").strip().lower().replace(" ", "_")
        if tools not in {"installed", "outdated"}:
            return False
        isolated = isolation_setting(detail.home_path)
        if isolated:
            raise RuntimeError(ISOLATED_MESSAGE)
        if isolated is None:
            return False
        now = time.monotonic()
        last = self._isolation_reapplied.get(uuid)
        if last is None or now - last >= ISOLATION_REAPPLY_EVERY_S:
            if not await self._reapply_isolation_off(uuid, detail, deadline):
                return False
        if not wait:
            return False
        delay = 1.0
        while True:
            left = deadline - loop.time()
            if left <= 0:
                return False
            await asyncio.sleep(min(delay, left))
            left = deadline - loop.time()
            if left <= 0.5:
                return False
            try:
                async with self._slots(uuid):
                    probe = await self._runner("exec", uuid, "true", timeout=max(0.5, min(8.0, left)))
            except Exception:
                probe = None
            if probe is not None and probe.ok:
                self._repair_notes[uuid] = SESSION_REPAIRED_NOTE
                return True
            delay = min(delay * 1.5, 4.0)

    async def _reapply_isolation_off(self, uuid: str, detail: Any, deadline: float) -> bool:
        """Set isolation off again after re-reading the setting. False when nothing should wait for Tools."""

        loop = asyncio.get_running_loop()
        # Read again right before the change: isolation someone turned on since the
        # first read must not be switched off here.
        isolated = isolation_setting(detail.home_path)
        if isolated:
            raise RuntimeError(ISOLATED_MESSAGE)
        if isolated is None:
            return False
        self._isolation_reapplied[uuid] = time.monotonic()
        left = deadline - loop.time()
        started = loop.time()
        failure: str | None = None
        if left < 1.0:
            failure = "this call had no time left to do it"
        else:
            try:
                result = await self._runner("set", uuid, "--isolate-vm", "off", timeout=min(ISOLATION_SET_TIMEOUT_S, left))
            except Exception as exc:  # a timeout or a missing prlctl
                failure = str(exc).strip() or type(exc).__name__
            else:
                if not result.ok:
                    failure = (result.stderr or result.stdout or "").strip() or f"prlctl set exited {result.returncode}"
        self._log_reapply(uuid, detail, failure, int((loop.time() - started) * 1000))
        if failure is not None:
            self._repair_notes[uuid] = ISOLATION_REAPPLY_FAILED_NOTE.format(detail=failure[:300].rstrip("."))
            return False
        return True

    def _log_reapply(self, uuid: str, detail: Any, failure: str | None, duration_ms: int) -> None:
        if self._activity is None:
            return
        try:
            self._activity.record(
                source="mac",
                action="isolation_reapply",
                summary="Set isolation off again: Parallels refused guest commands although the VM's settings say "
                "it is not isolated (usually right after a snapshot revert)",
                ok=failure is None,
                vm_uuid=uuid,
                vm_name=getattr(detail, "name", None),
                error=failure,
                duration_ms=duration_ms,
            )
        except Exception:  # the activity log must never break a guest command
            pass

    def take_repair_note(self, uuid: str) -> str | None:
        return self._repair_notes.pop(uuid, None)

    def forget_session(self, uuid: str) -> None:
        """Drop cached session state, e.g. after a snapshot revert."""

        self._sessions.pop(uuid, None)
        self._isolation_reapplied.pop(uuid, None)

    async def _refuse_configured_isolation(
        self, uuid: str, *, home_path: str | None = None, status_loaded: bool = False
    ) -> None:
        await refuse_guest_exec_if_isolated(
            self._vms, uuid, home_path=home_path, status_loaded=status_loaded
        )

    async def _check_isolated_refusal(self, uuid: str, returncode: int, stdout: str, stderr: str) -> None:
        """Raise ISOLATED_MESSAGE when the VM is isolated and prlctl refused guest exec."""

        if not parallels_refused_guest_exec(returncode, stdout, stderr):
            return
        try:
            detail = await self._vms.status(uuid)
        except Exception:
            return
        if isolation_setting(detail.home_path):
            raise RuntimeError(ISOLATED_MESSAGE)

    @property
    def vms(self) -> VmService:
        return self._vms

    async def session(
        self,
        vm: str,
        *,
        fresh: bool = False,
        timeout: float | None = None,
        attempts: int = 4,
        budget_s: float | None = None,
    ) -> GuestSession | None:
        """Who is signed in to the guest desktop (Linux and macOS guests; cached 20 s).

        ``timeout`` bounds each attempt. ``budget_s``, when given, bounds the whole lookup,
        retries and a session recovery included.
        """

        uuid = await self._vms.resolve(vm)
        await status_for_guest_exec(self._vms, uuid)
        cached = self._sessions.get(uuid)
        if cached and not fresh and time.monotonic() - cached[0] < 20:
            return cached[1]
        family = await self._vms.os_family(uuid)
        if family not in {"linux", "macos"}:
            return None
        script = MACOS_SESSION_SCRIPT if family == "macos" else LINUX_SESSION_SCRIPT
        result = None
        found: GuestSession | None = None
        explicit_none = False
        attempt_timeout = 20.0 if timeout is None else max(0.5, float(timeout))
        loop = asyncio.get_running_loop()
        deadline = None if budget_s is None else loop.time() + max(0.5, float(budget_s))

        def left() -> float:
            return float("inf") if deadline is None else deadline - loop.time()

        for attempt in range(max(1, int(attempts))):
            if attempt and left() < 0.5:
                break
            async with self._slots(uuid):
                result = await self._runner("exec", uuid, script, timeout=max(0.5, min(attempt_timeout, left())))
            if result.ok:
                text = result.stdout or ""
                explicit_none = any(line.strip() == "none" for line in text.splitlines())
                found = parse_session(text)
                # An empty or garbled success is a failed lookup, not "no user".
                # Only a literal ``none`` line means the guest has no regular account.
                if found is not None or explicit_none:
                    break
            else:
                await self._check_isolated_refusal(uuid, result.returncode, result.stdout, result.stderr)
                if not is_transient_exec_failure(result.returncode, result.stdout, result.stderr):
                    break
            await asyncio.sleep(0.3 * (attempt + 1))
        if (
            result is not None
            and not result.ok
            and await self.recover_session(
                uuid, f"{result.stderr}\n{result.stdout}", budget_s=min(attempt_timeout, max(0.0, left() * 2 / 3))
            )
            and left() >= 0.5
        ):
            async with self._slots(uuid):
                result = await self._runner("exec", uuid, script, timeout=max(0.5, min(attempt_timeout, left())))
            if result.ok:
                text = result.stdout or ""
                explicit_none = any(line.strip() == "none" for line in text.splitlines())
                found = parse_session(text)
        if result is not None and result.ok and (found is not None or explicit_none):
            # Tools answered. A reinstall flag stays until the guest reboots or the installer window passes.
            self._note_exec_success(uuid)
        elif result is not None and self._install_blocked(uuid, f"{result.stderr}\n{result.stdout}"):
            await self._raise_tools_or_isolation(uuid, TOOLS_INSTALLING_MESSAGE)
        elif result is not None and await self._tools_missing(uuid, f"{result.stderr}\n{result.stdout}"):
            await self._raise_tools_or_isolation(uuid, TOOLS_MISSING_MESSAGE)
        if result is None or not result.ok or (found is None and not explicit_none):
            # Never guess here: a failed lookup must not turn a user-level command
            # into a root one, and it must not be reported as "no regular user".
            detail = (result.stderr or result.stdout).strip() if result else "no response"
            message = f"Could not find out who is signed in to the guest: {detail or 'the session lookup returned nothing'}"
            if result is not None and session_unavailable(f"{result.stderr}\n{result.stdout}"):
                message = f"{message.rstrip('.')}. {SESSION_UNAVAILABLE_HINT}"
                failed = self.take_repair_note(uuid)
                if failed:
                    message = f"{message} {failed.rstrip('.')}."
            raise GuestSessionError(message)
        self._sessions[uuid] = (time.monotonic(), found)
        return found

    async def _prepare(
        self, uuid: str, command: list[str], *, user: str | None, admin: bool
    ) -> tuple[list[str], list[str], str, str | None]:
        """Turn (argv, identity) into prlctl exec arguments for this guest."""

        family = await self._vms.os_family(uuid)
        note: str | None = None
        if family in {"linux", "macos"}:
            prefix: list[str] = []
            if admin:
                ran_as = "root"
                prefix = list(ROOT_ENV) if family == "linux" else []
            elif user:
                ran_as = user
                if user != "root":
                    session = await self.session(uuid)
                    prefix = (
                        user_wrapper(session, family)
                        if session and session.user == user
                        else ["runuser", "-u", user, "--"] if family == "linux" else ["sudo", "-n", "-H", "-u", user, "--"]
                    )
            else:
                session = await self.session(uuid)
                if session is None:
                    raise GuestSessionError(
                        "The guest has no regular user account to run this as. Create one, or pass admin=true "
                        "to run it as root."
                    )
                else:
                    ran_as = session.user
                    prefix = user_wrapper(session, family)
                    if not session.signed_in:
                        note = f"nobody is signed in to the guest desktop; ran as {session.user} without a desktop session"
            return [shlex.join([*prefix, *command])], [], ran_as, note
        if user:
            return list(command), ["--user", user], user, None
        return list(command), [], "SYSTEM" if family == "windows" else "default", None

    async def execute_binary(
        self,
        vm: str,
        command: list[str],
        *,
        user: str | None = None,
        admin: bool = False,
        timeout: float | None = None,
        stdin: bytes | None = None,
        stdin_path: Path | None = None,
        on_stdin: Callable[[int], None] | None = None,
        retries: int = 3,
    ):
        """Like :meth:`execute` but returns raw stdout bytes (for tar streams).

        ``stdin_path`` is streamed to prlctl in chunks so a large copy is not held in memory.
        """

        from .prl import run_prlctl_binary

        uuid = await self._vms.resolve(vm)
        await status_for_guest_exec(self._vms, uuid)
        await self._require_commandable(uuid)
        argv, user_args, _, _ = await self._prepare(uuid, command, user=user, admin=admin)
        attempts = 0
        while True:
            attempts += 1
            async with self._slots(uuid):
                result = await run_prlctl_binary(
                    "exec",
                    uuid,
                    *user_args,
                    *argv,
                    timeout=self._timeout if timeout is None else timeout,
                    stdin=stdin,
                    stdin_path=stdin_path,
                    on_stdin=on_stdin,
                )
            stderr_text = result.stderr_bytes.decode(errors="replace")
            if not result.ok and attempts <= retries and is_transient_exec_failure(result.returncode, "" if not result.stdout_bytes else "x", stderr_text):
                await asyncio.sleep(0.3 * attempts)
                continue
            break
        if result.ok:
            self._note_exec_success(uuid)
        elif self._install_blocked(uuid, stderr_text + result.stdout_bytes.decode(errors="replace")):
            await self._raise_tools_or_isolation(uuid, TOOLS_INSTALLING_MESSAGE)
        return result

    async def execute(
        self,
        vm: str,
        command: list[str],
        *,
        user: str | None = None,
        admin: bool = False,
        timeout: float | None = None,
        retries: int = 3,
        retry_delay_s: float = 0.3,
        output_limit: int = MAX_OUTPUT_CHARS,
        stdin: str | bytes | None = None,
        bypass_tools_install: bool = False,
    ) -> GuestExecResult:
        """Run an argv vector in the guest, exactly as given.

        Parallels Tools runs Linux and macOS guest commands as ``bash -c "<argv
        joined with spaces>"``, which re-splits arguments and expands ``$()``,
        globs and pipes. Arguments are therefore shell-quoted here so the guest
        sees the same argv the caller passed.

        Identity: ``admin`` runs as root (Linux/macOS) or SYSTEM (Windows);
        ``user`` runs as that account; otherwise Linux/macOS commands run as the
        account signed in to the guest desktop (when nobody is signed in, the first
        regular account, saying so in ``note``). If the guest has no regular account
        or the lookup fails, GuestSessionError is raised: never a silent root. Windows commands run as
        SYSTEM unless ``user`` is given, because Parallels can only start a user
        process on Windows with that user's password.
        """

        if not command or any(not isinstance(arg, str) or not arg for arg in command):
            raise ValueError("command must contain at least one non-empty string")

        uuid = await self._vms.resolve(vm)
        await status_for_guest_exec(self._vms, uuid)
        await self._require_commandable(uuid, bypass_tools_install=bypass_tools_install)
        exec_timeout = self._timeout if timeout is None else timeout
        argv, user_args, ran_as, note = await self._prepare(uuid, command, user=user, admin=admin)
        loop = asyncio.get_running_loop()
        started = loop.time()

        attempts = 0
        max_attempts = max(1, 1 + retries)
        while True:
            attempts += 1
            async with self._slots(uuid):
                if stdin is not None:
                    result = await self._runner("exec", uuid, *user_args, *argv, timeout=exec_timeout, stdin=stdin)
                else:
                    result = await self._runner("exec", uuid, *user_args, *argv, timeout=exec_timeout)
            if not result.ok and attempts < max_attempts and is_transient_exec_failure(result.returncode, result.stdout, result.stderr):
                await asyncio.sleep(retry_delay_s * attempts)
                continue
            break

        try:
            detail = await self._vms.status(uuid)
            isolated = isolation_setting(detail.home_path)
        except Exception:
            isolated = None
        combined = f"{result.stderr}\n{result.stdout}"
        if (
            not result.ok
            and isolated
            and parallels_refused_guest_exec(result.returncode, result.stdout, result.stderr)
        ):
            raise RuntimeError(ISOLATED_MESSAGE)

        if session_refused(result.returncode, result.stdout, result.stderr):
            # The recovery (set call plus wait) is charged against this call's time left, and
            # leaves at least a third of it for the rerun, so the call never outlasts its timeout.
            left = exec_timeout - (loop.time() - started)
            recovered = await self.recover_session(
                uuid,
                f"{result.stderr}\n{result.stdout}",
                budget_s=max(0.0, left) if bypass_tools_install else max(0.0, left * 2 / 3),
                wait=not bypass_tools_install,
            )
            rerun_timeout = exec_timeout - (loop.time() - started)
            if recovered and rerun_timeout >= 0.5:
                # Tools refused before the command ran, and answers again now: run it once more.
                async with self._slots(uuid):
                    if stdin is not None:
                        result = await self._runner("exec", uuid, *user_args, *argv, timeout=rerun_timeout, stdin=stdin)
                    else:
                        result = await self._runner("exec", uuid, *user_args, *argv, timeout=rerun_timeout)

        if result.ok:
            self._note_exec_success(uuid)
        elif self._install_blocked(uuid, f"{result.stderr}\n{result.stdout}"):
            await self._raise_tools_or_isolation(uuid, TOOLS_INSTALLING_MESSAGE)
        elif not bypass_tools_install and session_refused(result.returncode, result.stdout, result.stderr):
            # Nothing ran. Say what to do instead of passing on prlctl's boot advice.
            failed = self.take_repair_note(uuid)
            extra = f" {failed.rstrip('.')}." if failed else ""
            raise GuestSessionError(f"{result.stderr.strip().rstrip('.')}. {SESSION_UNAVAILABLE_HINT}{extra}")
        repaired = self.take_repair_note(uuid)
        if repaired:
            note = f"{note}; {repaired}" if note else repaired

        stdout, stdout_truncated = _bounded(result.stdout, output_limit)
        stderr, stderr_truncated = _bounded(result.stderr, output_limit)
        return GuestExecResult(
            vm=vm,
            uuid=uuid,
            command=command,
            returncode=result.returncode,
            ok=result.ok,
            stdout=stdout,
            stderr=stderr,
            stdout_truncated=stdout_truncated,
            stderr_truncated=stderr_truncated,
            ran_as=ran_as,
            note=note,
        )

    async def run_shell(
        self,
        vm: str,
        script: str,
        *,
        shell: Shell = "auto",
        admin: bool = False,
        user: str | None = None,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
        timeout: float | None = None,
        output_limit: int = MAX_OUTPUT_CHARS,
        retries: int = 3,
    ) -> GuestExecResult:
        """Run a shell command line (pipes, &&, globs) in the guest's native shell."""

        if not script or not script.strip():
            raise ValueError("command must not be empty")
        uuid = await self._vms.resolve(vm)
        family = await self._vms.os_family(uuid)
        body = script
        if cwd is None and family != "windows":
            # Parallels starts guest commands in "/"; agents expect their home.
            body = 'cd -- "$HOME" 2>/dev/null\n' + script
        if family != "windows":
            # prlctl's own umask is often 0077, which makes files private to the
            # account that ran the command. 022 matches a normal login session.
            body = "umask 022\n" + body
        if shell in {"bash", "zsh"}:
            binary = "/bin/zsh" if shell == "zsh" else "/bin/bash"
            for key in env or {}:
                if not key.replace("_", "").isalnum() or key[0].isdigit():
                    raise ValueError(f"invalid environment variable name {key!r}")
            lines = [f"export {key}={shlex.quote(value)}" for key, value in (env or {}).items()]
            if cwd:
                lines.append(f"cd -- {shlex.quote(cwd)} || exit 1")
            wrapped = "\n".join([*lines, body]) if lines else body
            argv = [
                "/bin/sh",
                "-c",
                (
                    f'if [ ! -x {binary} ] && ! command -v {shell} >/dev/null 2>&1; then '
                    f'echo "{shell} is not installed in the guest. Use shell=bash or shell=sh." >&2; exit 127; fi; '
                    f'exec {binary} -lc "$1"'
                ),
                "pmcp-shell",
                wrapped,
            ]
        else:
            argv = shell_argv(body, family=family, shell=shell, cwd=cwd, env=env)
        result = await self.execute(
            uuid, argv, user=user, admin=admin, timeout=timeout, output_limit=output_limit, retries=retries
        )
        # Report the command as the caller wrote it, not our wrapper.
        return result.model_copy(update={"vm": vm, "command": [script]})
