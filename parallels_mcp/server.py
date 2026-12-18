"""MCP server: give AI agents a Parallels VM as their own computer.

Provides agent features (screen, keyboard, mouse, commands, files,
snapshots, sign-in, per-VM permissions, agents inside the VM) on top of
Parallels Desktop. Runs over stdio for agents on the Mac; the daemon serves the
same tools over streamable HTTP for agents inside a VM (see ``daemon.py``).
"""

from __future__ import annotations

import asyncio
import re
from datetime import datetime, timezone
import difflib
import functools
import json
import logging
import os
from pathlib import Path
import sys
from typing import Annotated, Any, Literal

from mcp.server import MCPServer
from mcp.server.elicitation import ElicitationResult
from mcp.server.mcpserver import Context, Elicit, Resolve
from mcp.server.mcpserver.exceptions import ToolError
from mcp_types import CallToolResult, TextContent, ToolAnnotations
from pydantic import BaseModel, Field

from . import version_label
from . import notes as agent_notes_store
from . import secrets as keychain
from .connect import ConnectError
from .computer import ComputerError, Geometry
from .desktop import cursor_report, find_files as find_guest_files, open_target, wait_for_window, windows as guest_windows
from .doctor import DoctorReport, run_doctor, run_doctor_report
from .files import DirListing, FileReadResult, FileWriteResult, outbox_target
from .gate import Consent, DestructiveConsent, Target, capture_for_model, heartbeat, image_block
from .guest import (
    ISOLATED_MESSAGE,
    ISOLATED_STATUS_HINT,
    ISOLATION_UNVERIFIED_MESSAGE,
    REVERT_ISOLATED_NOTE,
    REVERT_NOTE,
    TOOLS_INSTALLING_MESSAGE,
    GuestExecResult,
    apt_lock_hint,
    isolation_before_tools_hint,
    isolation_setting,
)
from .jobs import JobStartTimeout, JobStatus
from .keys import typeable
from .lifecycle import VmOperationResult
from .limits import FOREGROUND_LIMIT_S, HANDOFF_AFTER_S, JOB_LIST_BUDGET_S, byte_count, foreground_timeout, join_note
from .manage import (
    CloneResult,
    ConfigureResult,
    DeleteResult,
    HeadlessResult,
    NetworkConditionResult,
    PortForward,
    WindowsOptimizationResult,
    add_port_forward,
    configure_vm,
    list_port_forwards,
    move_vm_to_trash,
    remove_port_forward,
    tools_iso_path,
)
from .policy import NEW_VM, AgentControlError
from .services import get_services
from .sharing import SharedFolderResult
from .snapshots import Snapshot, SnapshotOperationResult
from .transfer import FileTransferResult
from .vm import VmStatus, boot_uptime_script, parse_boot_uptime

INSTRUCTIONS = """\
Use these tools to operate Parallels Desktop virtual machines as your own computer: see the screen, click, type, \
press keys, run shell commands (as the signed-in user or as admin/root), read and write files, use the clipboard, \
sign in at the login screen, start/stop VMs and take or revert snapshots. Nothing touches the user's Mac desktop.

When to use them: whenever a task needs an isolated, clean or disposable computer instead of the user's Mac, for \
example testing a script or package install on a fresh Linux, running untrusted code, checking what a clean OS \
ships with, or trying a server and confirming it responds. Also when the user asks about their VMs.
No suitable VM? vm_create with system="ubuntu-24.04" and generate_password=true installs Ubuntu unattended and \
saves the sign-in password (call vm_finish_install about every 2 minutes until finished=true). To try something \
without changing an existing shut-down VM, use vm_run_ephemeral (throwaway linked clone) or snapshot first.

Start with vm_list, then agent_status(vm) to learn what works in that VM right now.
Prefer vm_run (shell) for anything a command line can do: it is faster and more reliable than the GUI. Use \
vm_job_* for long tasks. Use the GUI tools for apps without a CLI, installers, dialogs and visual checks. \
vm_windows lists windows and can focus one; vm_open launches an app or URL; vm_find_files searches by file name; \
vm_cursor reports the pointer after you have moved it.
GUI loop: vm_screenshot -> act -> look. vm_click, vm_type, vm_key, vm_scroll, vm_drag and vm_act return a fresh \
screenshot after the screen settles, so you rarely need a separate vm_screenshot. Coordinates are pixels in the \
screenshot image you were given. vm_click_text clicks visible text by its label; vm_read_screen returns all text \
with positions; vm_act batches several actions in one call.
Take a snapshot (snapshot_create) before risky changes; snapshot_revert rolls back. agent_notes survive reverts. \
After snapshot_revert, call vm_wait_ready before vm_run; the revert also puts settings such as isolation back to \
the snapshot's. vm_configure(isolate=true) blocks guest commands, so for untrusted code that needs a shell, \
snapshot first, turn the shared clipboard off and remove shared folders instead.
After vm_start, vm_wait_ready waits until Parallels Tools answers. Pass until_ip=true (on vm_start or \
vm_wait_ready) to also wait for a usable IPv4 address; link-local 169.254.x.x and IPv6 do not count.
Permission errors mean the user has not allowed that action on this VM. Do not work around them; tell the user \
what to enable. If a call says the VM asks for approval before destructive actions, stop and tell the user; \
do not retry it. Ask the user before doing anything that reaches outside the VM (sending email, buying, posting).
"""

mcp = MCPServer(
    name="parallels",
    title="VMBridge",
    version=version_label(),
    description="Give AI agents a Parallels Desktop VM as their own computer: screen, input, commands, files, snapshots.",
    instructions=INSTRUCTIONS,
    # The SDK configures root logging here; keep it quiet unless debugging (stderr ends up in agents' MCP logs).
    log_level="DEBUG" if os.getenv("VMBRIDGE_DEBUG", os.getenv("PARALLELS_MCP_DEBUG", "0")).lower() in {"1", "true", "yes", "debug"} else "WARNING",
)

S = get_services()
logger = logging.getLogger("parallels_mcp.server")


async def _with_boot_uptime(status: VmStatus) -> VmStatus:
    """Replace Parallels' lifetime counter with this boot's uptime, or leave it null."""

    if (status.status or "").lower() != "running":
        return status.model_copy(update={"uptime_seconds": None})
    script = boot_uptime_script(status.os_family or "")
    if not script:
        return status
    try:
        if status.os_family == "windows":
            result = await S.guest.run_shell(status.uuid, script, timeout=3, retries=0)
        else:
            result = await S.guest.execute(status.uuid, ["/bin/sh", "-c", script], timeout=3, retries=0)
    except Exception:
        return status
    seconds = parse_boot_uptime(result.stdout if result.ok else "")
    if seconds is None:
        return status
    return status.model_copy(update={"uptime_seconds": seconds})


def _step_error(index: int, action: str, exc: BaseException, done: list[str]) -> str:
    detail = str(exc).strip()
    if detail.endswith("."):
        detail = detail[:-1].rstrip()
    return f"Step {index} ({action}) failed: {detail}. Completed before it: {', '.join(done) or 'nothing'}."

# Failures we anticipate (as opposed to bugs). Their messages are written for the
# agent — what the user must enable, what to try instead — so they must reach it.
# MCP SDK 2.3+ shows a model only "Error executing tool <name>" for anything but a
# ToolError, so these are re-raised as ToolError (2.0 already passed them through).
_ANTICIPATED = (RuntimeError, OSError, ValueError, TimeoutError, ConnectError)


def _anticipated(exc: BaseException) -> ToolError:
    from .prl import PrlCommandError, friendly_error, transient_error

    if isinstance(exc, PrlCommandError):
        return ToolError(friendly_error(exc.detail or str(exc)))
    text = str(exc)
    low = text.lower()
    if "permission denied" in low or "access is denied" in low or "operation not permitted" in low:
        return ToolError("Permission denied in the guest. Choose a writable location or allow administrator commands.")
    if transient_error(text):
        return ToolError("Parallels is temporarily busy or its guest connection is restarting. Try again shortly."
    )
    return ToolError(str(exc) or type(exc).__name__)


def _tool(*args: Any, **kwargs: Any):
    """``mcp.tool`` with anticipated failures reported to the agent as ToolError."""

    register = mcp.tool(*args, **kwargs)

    def decorate(fn):
        tool_name = kwargs.get("name") or fn.__name__

        @functools.wraps(fn)
        async def run(*call_args: Any, **call_kwargs: Any) -> Any:
            try:
                return await fn(*call_args, **call_kwargs)
            except ToolError:
                raise
            except AgentControlError as exc:
                # Refusals belong in the activity log too (the user sees what was tried);
                # ones raised inside an audited action are already there.
                if not getattr(exc, "_pmcp_logged", False):
                    ctx, vm = call_kwargs.get("ctx"), call_kwargs.get("vm")
                    S.gate.record_denied(ctx, vm, tool_name, exc, vm_uuid=await S.gate.vm_for_log(ctx, vm))
                raise _anticipated(exc) from exc
            except _ANTICIPATED as exc:
                raise _anticipated(exc) from exc

        register(run)
        return fn  # direct calls (tests, other tools) keep the original exceptions

    return decorate

# Annotations
_READ = ToolAnnotations(read_only_hint=True, idempotent_hint=True, destructive_hint=False, open_world_hint=False)
_INPUT = ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=True)
_EXEC = ToolAnnotations(read_only_hint=False, destructive_hint=True, idempotent_hint=False, open_world_hint=True)
_POWER = ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=True, open_world_hint=False)
_CHANGE = ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=False)
_DESTRUCTIVE = ToolAnnotations(read_only_hint=False, destructive_hint=True, idempotent_hint=False, open_world_hint=False)

_CORE = {"anthropic/alwaysLoad": True}

Button = Literal["left", "right", "middle", "back", "forward"]


async def _manage_consent(ctx: Context) -> Any:
    """Ask the human (MCP elicitation) when an agent needs 'manage all VMs' and it is off."""

    try:
        question = S.gate.manage_question(ctx)
    except _ANTICIPATED as exc:  # resolvers run outside the tool body
        raise _anticipated(exc) from exc
    return Elicit(question, Consent) if question else None


async def _manage_vm_consent(ctx: Context, vm: str | None = None) -> Any:
    """The same prompt for a call about one existing VM (names it; never asked for a VM that is off-limits)."""

    try:
        question = await S.gate.manage_vm_question(ctx, vm)
    except _ANTICIPATED as exc:
        raise _anticipated(exc) from exc
    return Elicit(question, Consent) if question else None


async def _port_forward_consent(ctx: Context, action: str = "list", vm: str | None = None) -> Any:
    return None if action == "list" else await _manage_vm_consent(ctx, vm)


async def _destructive_consent(ctx: Context, vm: str | None = None, force: bool = False, confirm: bool = True, what: str = "do this") -> Any:
    """Ask only when this call is the destructive one and this VM has the switch on."""

    if force is False and confirm is False:
        return None
    try:
        question = await S.gate.destructive_question(ctx, vm, what)
    except _ANTICIPATED as exc:
        raise _anticipated(exc) from exc
    return Elicit(question, DestructiveConsent) if question else None


async def _stop_approval(ctx: Context, vm: str | None = None, force: bool = False) -> Any:
    if not force:
        return None
    return await _destructive_consent(ctx, vm=vm, force=True, what="force stop this VM")


async def _revert_approval(ctx: Context, vm: str | None = None, confirm: bool = False) -> Any:
    if not confirm:
        return None
    return await _destructive_consent(ctx, vm=vm, confirm=True, what="revert this VM to a snapshot")


# A tool parameter filled by the server (never by the model): the outcome of the prompt.
ManageConsent = Annotated[ElicitationResult[Consent], Resolve(_manage_consent)]
ManageVmConsent = Annotated[ElicitationResult[Consent], Resolve(_manage_vm_consent)]
PortForwardConsent = Annotated[ElicitationResult[Consent], Resolve(_port_forward_consent)]
StopApproval = Annotated[ElicitationResult[DestructiveConsent], Resolve(_stop_approval)]
RevertApproval = Annotated[ElicitationResult[DestructiveConsent], Resolve(_revert_approval)]


def _vm_label(target: Target) -> str:
    return target.name


async def _geometry(target: Target) -> Geometry:
    # Coordinates come from the last screenshot the agent saw, whatever size it asked for.
    return await S.computer.geometry(target.uuid, S.gate.max_size(), agent_grid=True)


async def _require_live_guest(target: Target) -> None:
    """Screen and input need a running guest. A paused VM is frozen, same as suspended."""

    vms = getattr(S, "vms", None)
    if vms is None:
        return
    status = await vms.status(target.uuid)
    state = (status.status or "").strip().lower() or "unknown"
    if state != "running":
        raise ComputerError(
            f"The VM is {state}, so its screen and input are unavailable. Start or resume it first."
        )


def _point(geometry: Geometry, x: float, y: float) -> tuple[int, int]:
    geometry.require_on_grid(x, y)
    return geometry.to_screen(x, y)


def _grid_sentence(geometry: Geometry) -> str:
    return f" Grid is {geometry.shot_width}×{geometry.shot_height}."


def _tools_current(guest_version: str | None, host_text: str) -> bool:
    import re

    def numbers(text: str) -> tuple[int, ...]:
        match = re.search(r"(\d+(?:\.\d+)+)", text or "")
        if not match:
            return ()
        return tuple(int(part) for part in match.group(1).split("."))

    guest = numbers(guest_version or "")
    host = numbers(host_text or "")
    if not guest or not host:
        return False
    width = min(len(guest), len(host), 3)
    return guest[:width] == host[:width]


async def _install_boot_sample(uuid: str) -> tuple[int | None, str | None]:
    """Boot uptime and id before installtools. A failure just means there is no baseline."""

    from .lifecycle import parse_probe_boot

    try:
        family = await S.vms.os_family(uuid)
    except Exception:
        family = "linux"
    if family == "windows":
        script = (
            "[int]((Get-Date).ToUniversalTime() - "
            "(Get-CimInstance Win32_OperatingSystem).LastBootUpTime.ToUniversalTime()).TotalSeconds"
        )
        try:
            result = await S.guest.run_shell(uuid, script, admin=True, timeout=8, retries=0)
        except Exception:
            return None, None
        return parse_probe_boot(result.stdout, "") if result.ok else (None, None)
    try:
        result = await S.guest.execute(
            uuid,
            ["sh", "-c", "cut -d. -f1 /proc/uptime 2>/dev/null; cat /proc/sys/kernel/random/boot_id 2>/dev/null || true"],
            admin=True,
            timeout=8,
            retries=0,
            bypass_tools_install=True,
        )
    except Exception:
        return None, None
    if not result.ok:
        return None, None
    return parse_probe_boot(result.stdout, "")


def _log_copy_finished(target: Target, action: str, summary: str):
    """Log the real end of a copy that was handed back while it was still running."""

    def record(ok: bool, message: str) -> None:
        S.log.record(
            source=target.scope.label,
            client=target.client,
            action=action,
            summary=f"{summary}: {message}"[:500],
            ok=ok,
            error=None if ok else message[:1000],
            vm_uuid=target.uuid,
            vm_name=target.name,
        )

    return record


def _text(text: str, data: dict[str, Any] | None = None) -> CallToolResult:
    body = text if not data else text + "\n" + json.dumps(data, indent=2, default=str)
    return CallToolResult(content=[TextContent(type="text", text=body)])


def _require_mac(target: Target, what: str) -> None:
    if target.scope.kind == "inside":
        raise AgentControlError(f"{what} is not available to agents inside a VM.")


# ---------------------------------------------------------------------------------
# Discovery
# ---------------------------------------------------------------------------------


@_tool(title="List VMs", annotations=_READ, meta=_CORE)
async def vm_list(ctx: Context) -> list[dict[str, Any]]:
    """List Parallels VMs with power state, OS, IP, Parallels Tools state and what agents may do on each."""

    scope = S.gate.scope(ctx)
    rows = []
    for vm in await S.vms.inventory():
        if scope.kind == "inside" and vm.uuid != scope.vm_uuid:
            continue
        rows.append(
            {
                "name": vm.name,
                "uuid": vm.uuid,
                "state": vm.status,
                "os": vm.os,
                "os_family": vm.os_family,
                "ip": vm.ip_address,
                "parallels_tools": vm.guest_tools_state,
                "agent": S.policy.describe(vm.uuid),
            }
        )
    return rows


@_tool(title="VM status", annotations=_READ)
async def vm_status(ctx: Context, vm: str | None = None) -> VmStatus:
    """Detailed status of one VM: state, OS, Tools version, IPs, CPUs, memory, network, clipboard sharing."""

    target = await S.gate.target(ctx, vm, "screen")
    return await _with_boot_uptime(await S.vms.status(target.uuid))


@_tool(title="What can the agent do in this VM?", annotations=_READ, meta=_CORE)
async def agent_status(ctx: Context, vm: str | None = None) -> dict[str, Any]:
    """Everything an agent needs to know before working in a VM: whether it is running, whether the screen and
    absolute mouse are available, whether commands work and as whom, admin access, typing methods, the stored
    sign-in password, your permissions, and recent agent notes (which survive snapshot reverts)."""

    target = await S.gate.target(ctx, vm, "screen")
    status = await _with_boot_uptime(await S.vms.status(target.uuid))
    policy = S.policy.describe(target.uuid)
    report: dict[str, Any] = {
        "version": version_label(),
        "vm": status.name,
        "uuid": status.uuid,
        "state": status.status,
        "os": status.os,
        "os_family": status.os_family,
        "ip": status.ip_address,
        "uptime_seconds": status.uptime_seconds,
        "lifetime_uptime_seconds": status.lifetime_uptime_seconds,
        "parallels_tools": status.guest_tools_state,
        "you_are": "agent inside this VM" if target.scope.kind == "inside" else "agent on the Mac",
        "permissions": policy,
    }
    hints: list[str] = []
    running = status.status.lower() == "running"
    if running:
        try:
            info = await S.computer.display_info(target.uuid, fresh=True)
            geometry = Geometry.fit(int(info["width"]), int(info["height"]), *S.gate.max_size())
            report["screen"] = {
                "available": True,
                "guest_resolution": [info["width"], info["height"]],
                "screenshot_size": [geometry.shot_width, geometry.shot_height],
                "absolute_mouse": bool(info.get("sliding_mouse", True)),
                "dynamic_resolution": bool(info.get("dynamic_resolution", False)),
            }
        except Exception as exc:
            report["screen"] = {"available": False, "error": str(exc)}
    else:
        report["screen"] = {"available": False, "reason": f"VM is {status.status}"}
        hints.append("Start or resume the VM with vm_start / vm_resume.")

    tools_ok = (status.guest_tools_state or "") in {"installed", "outdated"}
    installing = S.guest.tools_install_pending(target.uuid)
    commands: dict[str, Any] = {"available": running and tools_ok and not installing}
    # An unreadable config.pvs makes prlctl report Tools as missing. Rank isolation
    # before that hint, and before the installing hint: isolated, then unverified
    # (a status() failure or unreadable config.pvs), and only then the Tools messages.
    ahead = (
        isolation_before_tools_hint(status.home_path, isolated_message=ISOLATED_STATUS_HINT)
        if installing or (running and not tools_ok)
        else None
    )
    if ahead:
        commands["available"] = False
        hints.append(ahead)
    elif installing:
        hints.append(TOOLS_INSTALLING_MESSAGE)
    elif running and tools_ok:
        try:
            if status.os_family in {"linux", "macos"}:
                session = await S.guest.session(target.uuid, fresh=True)
                commands["runs_as"] = session.user if session else "root"
                commands["desktop_signed_in"] = bool(session and session.signed_in)
                if session and not session.signed_in:
                    hints.append("Nobody is signed in to the guest desktop. Use vm_sign_in if a password is stored.")
                    if status.os_family == "linux":
                        hints.append(
                            "At Ubuntu's GDM login screen, click the user's name on the list (for example with "
                            "vm_click), then call vm_sign_in."
                        )
            else:
                commands["runs_as"] = "SYSTEM"
                hints.append(
                    "Windows guest: Parallels runs guest commands as SYSTEM, so vm_run, vm_exec, file and clipboard "
                    "tools, plus vm_windows, vm_open and vm_find_files, count as administrator actions, and per-user state (the user's clipboard, HKCU, their "
                    "%TEMP%) is SYSTEM's, not the signed-in user's. Use the GUI (vm_type, vm_key) for user-level steps."
                )
            commands["admin_available"] = policy["admin_exec"]
        except Exception as exc:
            if str(exc) in {ISOLATED_MESSAGE, ISOLATION_UNVERIFIED_MESSAGE}:
                commands["available"] = False
                hints.append(ISOLATED_STATUS_HINT if str(exc) == ISOLATED_MESSAGE else ISOLATION_UNVERIFIED_MESSAGE)
            else:
                commands["error"] = str(exc)
    elif running:
        hints.append(
            "Parallels Tools is not installed, so vm_run/vm_exec/files/clipboard do not work yet. "
            "Use vm_install_tools, or drive the GUI with screenshots and input."
        )
    report["commands"] = commands
    layout = None
    if commands.get("available"):
        layout, hostname = await _guest_layout_and_name(target.uuid, status.os_family or "")
        if hostname:
            report["computer_name"] = hostname
    desktop_session = status.os_family == "windows" or bool(commands.get("desktop_signed_in"))
    if isinstance(report.get("screen"), dict) and report["screen"].get("available"):
        # Dynamic resolution works at a login screen once Tools is installed.
        # The SDK flag is often false there even though vm_set_resolution succeeds.
        if running and tools_ok:
            report["screen"]["dynamic_resolution"] = True
        remembered = S.computer._grid.get(target.uuid)
        fitted = report["screen"].get("screenshot_size")
        if remembered and fitted and list(fitted) != [remembered.shot_width, remembered.shot_height]:
            report["screen"]["click_grid"] = [remembered.shot_width, remembered.shot_height]
        else:
            report["screen"]["click_grid"] = fitted
    report["typing"] = {
        "keys_assume": "US keyboard positions",
        "guest_layout": layout or "unknown",
        "methods": ["keys", "paste"] if commands.get("available") and desktop_session else ["keys"],
    }
    if layout and not layout.lower().startswith(("us", "en-us", "com.apple.keylayout.us", "abc")):
        hints.append(
            f"The guest keyboard layout is {layout!r}, not US: vm_type with method='keys' may type wrong symbols; "
            "use method='paste' for text."
        )
    try:
        stored = await keychain.has_password(target.uuid)
    except Exception:
        stored = False
    report["sign_in"] = {"password_stored": stored, "user": policy.get("signin_user")}
    report["notes"] = agent_notes_store.read_notes(target.uuid, limit=5)
    report["background_jobs"] = len(S.jobs.list(target.uuid))
    if hints:
        report["hints"] = hints
    return report


async def _guest_layout_and_name(uuid: str, family: str) -> tuple[str | None, str | None]:
    """The guest's first keyboard layout and computer name (best effort, never raises)."""

    try:
        if family == "windows":
            result = await S.guest.run_shell(
                uuid, "$env:COMPUTERNAME; (Get-WinUserLanguageList)[0].InputMethodTips[0]", timeout=20
            )
        elif family == "macos":
            result = await S.guest.run_shell(
                uuid,
                "scutil --get ComputerName; defaults read com.apple.HIToolbox AppleCurrentKeyboardLayoutInputSourceID 2>/dev/null",
                timeout=20,
            )
        else:
            result = await S.guest.run_shell(
                uuid, "hostname; gsettings get org.gnome.desktop.input-sources sources 2>/dev/null || setxkbmap -query 2>/dev/null | awk '/layout/{print $2}'",
                timeout=20,
            )
    except Exception:
        return None, None
    if not result.ok:
        return None, None
    lines = [line.strip() for line in result.stdout.splitlines() if line.strip()]
    name = lines[0] if lines else None
    raw = lines[1] if len(lines) > 1 else ""
    layout = None
    if family == "linux" and raw.startswith("["):
        import re

        found = re.findall(r"'xkb',\s*'([^']+)'", raw)
        layout = found[0] if found else None
    elif raw:
        layout = raw.rsplit(".", 1)[-1] if family == "macos" else raw
    return layout, name


# ---------------------------------------------------------------------------------
# Screen
# ---------------------------------------------------------------------------------


@_tool(title="Screenshot", annotations=_READ, structured_output=False, meta=_CORE)
async def vm_screenshot(
    ctx: Context,
    vm: str | None = None,
    region: list[float] | None = None,
    max_width: int | None = None,
    max_height: int | None = None,
    format: Literal["png", "jpeg"] = "png",
    output_path: str | None = None,
) -> CallToolResult:
    """Capture the VM's screen and return it as an image.

    Click coordinates for the other tools are pixels in this image. `region` [x, y, width, height] (in those same
    coordinates) zooms into part of the screen at full detail; coordinates in a zoomed image are NOT valid for
    clicks: convert with x = region_x + zx * region_width / zoom_width. `output_path` also saves the image on the Mac.
    Captures are limited to 90 a minute per VM. Slow down and use vm_run or vm_act instead of polling the screen.
    """

    target = await S.gate.target(ctx, vm, "screen")
    size = (max_width or S.gate.max_size()[0], max_height or S.gate.max_size()[1])
    async with S.gate.audit(target, "vm_screenshot", "screenshot" + (f" region {region}" if region else "")):
        await _require_live_guest(target)
        # A zoom region is read off the agent's last full screenshot, whatever its size.
        grid = await _geometry(target) if region else None
        shot = await capture_for_model(S.computer, target.uuid, size, region=region, image_format=format, region_grid=grid)
    from .gate import asleep_display_hint

    data: dict[str, Any] = {**shot.geometry.describe(), "image_size": list(shot.image_size)}
    hint = await asleep_display_hint(S.computer, target.uuid)
    if hint:
        data["display_hint"] = hint
    if region:
        data["zoom"] = {"region": region, "note": "Zoomed image: do not click using its coordinates."}
    if output_path:
        _require_mac(target, "Saving screenshots on the Mac")
        dest = Path(output_path).expanduser().resolve()
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(shot.data)
        data["saved_to"] = str(dest)
    text = f"Screenshot of {target.name}"
    if data.get("display_hint"):
        text += " " + str(data["display_hint"])
    return CallToolResult(content=[TextContent(type="text", text=text + "\n" + json.dumps(data)), image_block(shot)])


@_tool(title="Read text on screen", annotations=_READ)
async def vm_read_screen(ctx: Context, vm: str | None = None, region: list[float] | None = None) -> dict[str, Any]:
    """Recognize all text on the VM screen (macOS Vision OCR on the Mac) with positions in screenshot coordinates.

    Returns lines with their bounding boxes and centers, top-to-bottom. Use the center to click. `region` limits
    recognition to [x, y, width, height] in screenshot coordinates. An empty first read is tried once more."""

    from .ocr import recognize_text

    target = await S.gate.target(ctx, vm, "screen")
    async with S.gate.audit(target, "vm_read_screen", "read screen text"):
        await _require_live_guest(target)
        geometry, boxes = await _ocr(target, region, recognize_text)
    return {"screenshot_size": [geometry.shot_width, geometry.shot_height], "lines": boxes}


async def _ocr(target: Target, region: list[float] | None, recognizer, query: str | None = None, exact: bool = False):
    """OCR a native-resolution capture and map boxes into screenshot coordinates."""

    S.computer.note_capture(target.uuid)
    geometry = await _geometry(target)
    # A full read (no query) is tried twice. The first capture after the display
    # link comes up can be a blank frame that OCR reports as no text; the next
    # one has the desktop. A search already retries in _locate_for_click.
    attempts = 2 if query is None else 1
    last: list[dict[str, Any]] = []
    for attempt in range(attempts):
        if attempt:
            await S.computer.wait_until_settled(target.uuid, timeout_s=1.2, min_wait_s=0.25)
        # A window being mapped can leave a black area in the framebuffer for a moment;
        # OCR of that frame would miss text that is really there (cheap when it is fine).
        await S.computer.wait_for_complete_frame(target.uuid)
        native = await S.computer.steady_screenshot(target.uuid, max_size=(10000, 10000), region=None)
        if region:
            rx, ry, rw, rh = region
        else:
            rx, ry, rw, rh = 0, 0, geometry.shot_width, geometry.shot_height
        if query is None:
            found = await recognizer(native.data)
        else:
            found = await recognizer(native.data, query, exact=exact)
        results = []
        for box in found:
            x0, y0 = geometry.to_shot(box.x, box.y)
            x1, y1 = geometry.to_shot(box.x + box.width, box.y + box.height)
            cx, cy = (x0 + x1) // 2, (y0 + y1) // 2
            if not (rx <= cx <= rx + rw and ry <= cy <= ry + rh):
                continue
            results.append(
                {
                    "text": box.text,
                    "confidence": round(float(box.confidence), 3),
                    "box": [x0, y0, max(1, x1 - x0), max(1, y1 - y0)],
                    "center": [cx, cy],
                }
            )
        last = results
        if results:
            return geometry, results
    return geometry, last


async def _locate_for_click(target: Target, text: str, *, exact: bool = False):
    """Find text by OCR; if it is not there, let the screen settle and look once more.

    The screen is often still changing right after the previous action (a dialog
    sliding in, typed text still being drawn, a button redrawing on hover), and a
    miss fails the step. Costs nothing when the text is found at once.
    """

    from .ocr import locate_text

    geometry, matches = await _ocr(target, None, locate_text, query=text, exact=exact)
    if not matches:
        await S.computer.wait_until_settled(target.uuid, timeout_s=2.0)
        geometry, matches = await _ocr(target, None, locate_text, query=text, exact=exact)
    return geometry, matches


@_tool(title="Find text on screen", annotations=_READ)
async def vm_find_text(ctx: Context, text: str, vm: str | None = None, exact: bool = False) -> dict[str, Any]:
    """Find where `text` appears on the VM screen (OCR). Returns matches best-first with boxes and click centers
    in screenshot coordinates. Case-insensitive; falls back to fuzzy matching. Use vm_click_text to click one."""

    from .ocr import locate_text

    target = await S.gate.target(ctx, vm, "screen")
    async with S.gate.audit(target, "vm_find_text", f"find text {text[:40]!r}"):
        await _require_live_guest(target)
        geometry, matches = await _locate_for_click(target, text, exact=exact)
    return {"query": text, "matches": matches, "screenshot_size": [geometry.shot_width, geometry.shot_height]}


@_tool(title="Wait", annotations=_READ, structured_output=False)
async def vm_wait(
    ctx: Context,
    vm: str | None = None,
    seconds: float | None = None,
    until_text: str | None = None,
    until_text_gone: str | None = None,
    until_change: bool = False,
    until_window: Annotated[str | None, Field(description="Wait until a window's app, title, or class contains this text.")] = None,
    timeout_s: float = 30.0,
    screenshot: bool = True,
) -> CallToolResult:
    """Wait for something on screen, then return a screenshot.

    One of: `seconds` (fixed pause), `until_text` (wait for text to appear, via OCR), `until_text_gone` (wait for
    a progress label such as "Installing" to disappear), `until_change` (wait for any visible change), or `until_window`
    (wait until a window app, title, or class contains that text). `until_window` uses the same listing as
    `vm_windows`, including the Linux wmctrl and signed-in-desktop errors, and returns that window list.
    Gives up after `timeout_s` and says so."""

    window_query = " ".join(until_window.split()) if until_window is not None else ""
    if until_window is not None and not window_query:
        raise ValueError("until_window needs a window title or app name.")
    if window_query:
        target = await S.gate.target(ctx, vm, "exec", read_only=True)
        if screenshot:
            await S.gate.require(target, "screen")
    else:
        target = await S.gate.target(ctx, vm, "screen")
    requested = max(0.0, float(timeout_s))
    timeout_s = min(requested, FOREGROUND_LIMIT_S)
    clamp_note = (
        f" Clamped the wait to {FOREGROUND_LIMIT_S:.0f}s (you asked for {requested:.0f}s)."
        if requested > FOREGROUND_LIMIT_S
        else ""
    )
    if screenshot or seconds is None:
        await _require_live_guest(target)
    outcome = "waited"
    met = True
    remaining_s = 0.0
    window_list: dict[str, Any] | None = None
    async with S.gate.audit(target, "vm_wait", "wait"), heartbeat(ctx, "Waiting"):
        if seconds is not None:
            asked = max(0.0, float(seconds))
            waited = min(asked, FOREGROUND_LIMIT_S)
            await asyncio.sleep(waited)
            if asked > waited:
                met = False
                remaining_s = asked - waited
                outcome = f"Waited {waited:.0f}s of {asked:.0f}s. Not met yet; call again."
            else:
                outcome = f"Waited {asked}s."
        elif until_change:
            changed = await S.computer.wait_for_change(target.uuid, timeout_s=timeout_s)
            met = bool(changed)
            outcome = "The screen changed." if changed else f"No change within {timeout_s}s."
        elif until_text or until_text_gone:
            from .ocr import locate_text

            query = until_text or until_text_gone or ""
            deadline = asyncio.get_running_loop().time() + timeout_s
            satisfied = False
            while True:
                _, matches = await _ocr(target, None, locate_text, query=query)
                present = bool(matches)
                if (until_text and present) or (until_text_gone and not present):
                    satisfied = True
                    break
                if asyncio.get_running_loop().time() >= deadline:
                    break
                await asyncio.sleep(1.0)
            met = satisfied
            if until_text:
                outcome = f"Found {query!r}." if satisfied else f"{query!r} did not appear within {timeout_s}s."
            else:
                outcome = f"{query!r} is gone." if satisfied else f"{query!r} was still there after {timeout_s}s."
        elif window_query:
            found = await wait_for_window(S.guest, target.uuid, window_query, timeout_s=timeout_s)
            met = bool(found.get("matched"))
            outcome = (
                f"Window {window_query!r} is open."
                if met
                else f"Window {window_query!r} did not appear within {timeout_s}s."
            )
            window_list = {key: value for key, value in found.items() if key != "matched"}
        else:
            raise ValueError("Pass seconds, until_text, until_text_gone, until_change, or until_window.")
    if not met and seconds is None and requested > timeout_s:
        remaining_s = requested - timeout_s
        outcome += " Not met yet; call again."
    outcome += clamp_note
    data: dict[str, Any] = {"met": met}
    if remaining_s > 0:
        data["still_waiting"] = True
        data["remaining_s"] = remaining_s
    if window_list:
        data.update(window_list)
    return await S.gate.reply(target, outcome, screenshot=screenshot, settle=False, data=data)


# ---------------------------------------------------------------------------------
# Mouse and keyboard
# ---------------------------------------------------------------------------------


@_tool(title="Click", annotations=_INPUT, structured_output=False, meta=_CORE)
async def vm_click(
    ctx: Context,
    x: float,
    y: float,
    vm: str | None = None,
    button: Button = "left",
    count: int = 1,
    modifiers: list[str] | None = None,
    screenshot: bool = True,
) -> CallToolResult:
    """Click at (x, y) in screenshot coordinates. count=2 double-clicks, 3 triple-clicks. modifiers e.g.
    ["shift"], ["ctrl"], ["super"] (Windows key / macOS Command). Returns a screenshot after the screen settles."""

    target = await S.gate.target(ctx, vm, "input")
    async with S.gate.audit(target, "vm_click", f"{button} click x{count} at ({x:.0f}, {y:.0f})"):
        await _require_live_guest(target)
        geometry = await _geometry(target)
        sx, sy = _point(geometry, x, y)
        await S.computer.click(target.uuid, sx, sy, button=button, count=count, modifiers=modifiers or ())
    times = "" if count == 1 else " twice" if count == 2 else f" {count} times"
    return await S.gate.reply(
        target,
        f"Clicked {button}{times} at ({x:.0f}, {y:.0f}).{_grid_sentence(geometry)}",
        screenshot=screenshot,
        data={"grid": [geometry.shot_width, geometry.shot_height], "count": count},
    )


@_tool(title="Click text", annotations=_INPUT, structured_output=False)
async def vm_click_text(
    ctx: Context,
    text: str,
    vm: str | None = None,
    occurrence: int = 1,
    button: Button = "left",
    count: int = 1,
    exact: bool = False,
    screenshot: bool = True,
) -> CallToolResult:
    """Click the visible text `text` (a button label, menu item, link, and similar), found by OCR. With several matches,
    `occurrence` N clicks the Nth one in the order vm_find_text lists them: exact matches first, then whole words,
    then partial words, each in reading order. Fails without clicking if the text is not on screen."""

    target = await S.gate.target(ctx, vm, "input")
    async with S.gate.audit(target, "vm_click_text", f"click text {text[:40]!r}"):
        await _require_live_guest(target)
        geometry, matches = await _locate_for_click(target, text, exact=exact)
        if not matches:
            raise ComputerError(f"{text!r} is not visible on the screen. Take a screenshot to see what is there.")
        if occurrence < 1 or occurrence > len(matches):
            raise ComputerError(f"There are {len(matches)} match(es) for {text!r} on screen; occurrence must be 1-{len(matches)}.")
        match = matches[occurrence - 1]  # same order as vm_find_text
        sx, sy = geometry.to_screen(*match["center"])
        await S.computer.click(target.uuid, sx, sy, button=button, count=count)
    return await S.gate.reply(
        target, f"Clicked {match['text']!r} at ({match['center'][0]}, {match['center'][1]}).", screenshot=screenshot
    )


@_tool(title="Mouse move / press / release", annotations=_INPUT, structured_output=False)
async def vm_mouse(
    ctx: Context,
    action: Literal["move", "down", "up"],
    vm: str | None = None,
    x: float | None = None,
    y: float | None = None,
    button: Button = "left",
    screenshot: bool = False,
) -> CallToolResult:
    """Low-level mouse: move the pointer (hover), or press/release a button (for custom drags or long presses).
    Coordinates in screenshot space; down/up without x and y act where the pointer last went (pass x and y if the
    pointer has not been moved or clicked yet). Prefer vm_click and vm_drag for normal use."""

    target = await S.gate.target(ctx, vm, "input")
    async with S.gate.audit(target, "vm_mouse", f"mouse {action}" + (f" at ({x:.0f}, {y:.0f})" if x is not None and y is not None else "")):
        await _require_live_guest(target)
        geometry = await _geometry(target)
        point = _point(geometry, x, y) if x is not None and y is not None else None
        if action == "move":
            if point is None:
                raise ValueError("move needs x and y")
            await S.computer.move(target.uuid, *point)
        else:
            await S.computer.button(
                target.uuid, button=button, down=action == "down", x=point[0] if point else None, y=point[1] if point else None
            )
    return await S.gate.reply(target, f"Mouse {action} done.", screenshot=screenshot)


@_tool(title="Where is the pointer?", annotations=_READ)
async def vm_cursor(ctx: Context, vm: str | None = None) -> dict[str, Any]:
    """The pointer position in screenshot coordinates, after this server has moved or clicked it.

    The guest does not report the pointer on its own, so this is unknown until vm_mouse, vm_click or vm_drag
    has run. x and y match the grid of the last full screenshot."""

    target = await S.gate.target(ctx, vm, "screen", read_only=True)
    geometry = await _geometry(target)
    return cursor_report(geometry, S.computer.cursor(target.uuid))


@_tool(title="Drag", annotations=_INPUT, structured_output=False)
async def vm_drag(
    ctx: Context,
    from_x: float,
    from_y: float,
    to_x: float,
    to_y: float,
    vm: str | None = None,
    button: Button = "left",
    via: list[list[float]] | None = None,
    duration_ms: int = 450,
    modifiers: list[str] | None = None,
    screenshot: bool = True,
) -> CallToolResult:
    """Press at (from_x, from_y), move to (to_x, to_y), optionally through `via` points [[x, y], <point>], and release.
    For moving windows, selecting text, sliders, drag-and-drop. Screenshot coordinates."""

    target = await S.gate.target(ctx, vm, "input")
    async with S.gate.audit(target, "vm_drag", f"drag ({from_x:.0f},{from_y:.0f}) -> ({to_x:.0f},{to_y:.0f})"):
        await _require_live_guest(target)
        geometry = await _geometry(target)
        points = [(from_x, from_y), *[(p[0], p[1]) for p in (via or [])], (to_x, to_y)]
        await S.computer.drag(
            target.uuid,
            [_point(geometry, px, py) for px, py in points],
            button=button,
            duration_ms=max(50, min(int(duration_ms), 10_000)),
            modifiers=modifiers or (),
        )
    return await S.gate.reply(target, "Dragged.", screenshot=screenshot)


@_tool(title="Scroll", annotations=_INPUT, structured_output=False)
async def vm_scroll(
    ctx: Context,
    direction: Literal["up", "down", "left", "right"],
    vm: str | None = None,
    x: float | None = None,
    y: float | None = None,
    amount: int = 3,
    modifiers: list[str] | None = None,
    screenshot: bool = True,
) -> CallToolResult:
    """Scroll the mouse wheel `amount` notches at (x, y) (default: screen center). Content under the pointer
    scrolls; take the returned screenshot before clicking, as things move."""

    target = await S.gate.target(ctx, vm, "input")
    async with S.gate.audit(target, "vm_scroll", f"scroll {direction} x{amount}"):
        await _require_live_guest(target)
        geometry = await _geometry(target)
        cx = geometry.shot_width / 2 if x is None else x
        cy = geometry.shot_height / 2 if y is None else y
        if x is not None or y is not None:
            geometry.require_on_grid(cx, cy)
        sx, sy = geometry.to_screen(cx, cy)
        await S.computer.scroll(target.uuid, sx, sy, direction=direction, amount=amount, modifiers=modifiers or ())
    return await S.gate.reply(target, f"Scrolled {direction} {amount}.", screenshot=screenshot)


async def _type(target: Target, text: str, method: str, submit: bool) -> str:
    family = await S.vms.os_family(target.uuid)
    chosen = method
    if method == "auto":
        chosen = "keys" if typeable(text) else "paste"
    if chosen == "keys":
        await S.computer.type_keys(target.uuid, text)
    elif chosen == "paste":
        await S.gate.require(target, "clipboard")  # pasting goes through the guest clipboard
        await S.clipboard.set(target.uuid, text)
        await asyncio.sleep(0.4)
        await S.computer.press(target.uuid, ["super+v" if family == "macos" else "ctrl+v"])
    else:
        raise ValueError("method must be auto, keys or paste")
    if submit:
        await asyncio.sleep(0.05)
        await S.computer.press(target.uuid, ["Return"])
    return chosen


@_tool(title="Type text", annotations=_INPUT, structured_output=False, meta=_CORE)
async def vm_type(
    ctx: Context,
    text: str,
    vm: str | None = None,
    method: Literal["auto", "keys", "paste"] = "auto",
    submit: bool = False,
    screenshot: bool = True,
) -> CallToolResult:
    """Type text into whatever has keyboard focus in the VM (click a field first). `\\n` presses Return, `\\t` Tab.
    method=keys sends real keystrokes (US layout); paste puts the text on the guest clipboard and presses
    Ctrl/Cmd+V (needs Parallels Tools; use it for emoji/accents/non-Latin text); auto picks. submit=true presses
    Return afterwards."""

    target = await S.gate.target(ctx, vm, "input")
    async with S.gate.audit(target, "vm_type", f"type {len(text)} characters" + (" + Return" if submit else "")):
        await _require_live_guest(target)
        used = await _type(target, text, method, submit)
    return await S.gate.reply(target, f"Typed {len(text)} characters ({used}).", screenshot=screenshot)


@_tool(title="Press keys", annotations=_INPUT, structured_output=False, meta=_CORE)
async def vm_key(
    ctx: Context,
    keys: list[str] | str,
    vm: str | None = None,
    repeat: int = 1,
    hold_seconds: float | None = None,
    screenshot: bool = True,
) -> CallToolResult:
    """Press keys or shortcuts in order: e.g. "Return", "Escape", "Tab", "ctrl+c", "ctrl+shift+t", "alt+F4",
    "super" (Windows key / macOS Command), "super+space", "Page_Down", "F5". A list presses each in turn.
    `repeat` repeats the whole sequence; `hold_seconds` holds a single chord down (e.g. to keep a key pressed)."""

    target = await S.gate.target(ctx, vm, "input")
    chords = [keys] if isinstance(keys, str) else list(keys)
    if not chords:
        raise ValueError("keys must not be empty")
    async with S.gate.audit(target, "vm_key", "keys " + ", ".join(chords)[:120] + (f" x{repeat}" if repeat > 1 else "")):
        await _require_live_guest(target)
        if hold_seconds:
            if len(chords) != 1:
                raise ValueError("hold_seconds works with exactly one chord")
            from .keys import split_chord

            await S.computer.hold(target.uuid, split_chord(chords[0]), hold_seconds)
        else:
            await S.computer.press(target.uuid, chords, repeat=repeat)
    times = f" {repeat} times" if repeat > 1 else ""
    held = f" and held it for {hold_seconds:g}s" if hold_seconds else ""
    return await S.gate.reply(target, "Pressed " + ", ".join(chords) + times + held + ".", screenshot=screenshot)


@_tool(title="Send keystrokes (legacy)", annotations=_INPUT, structured_output=False)
async def vm_send_keys(ctx: Context, keys: list[str] | str, vm: str | None = None, delay_ms: int = 50) -> CallToolResult:
    """Older combined keys/text tool kept for compatibility: each item is a key or chord ("win+r", "enter") or a
    string to type. Prefer vm_key and vm_type."""

    from .keys import MODIFIERS, normalize_key, split_chord

    def is_key(item: str) -> bool:
        """A key name ("enter") or a chord whose leading parts are modifiers ("win+r"). "1+1" is text."""

        if len(item) <= 1 or not item.strip("+"):
            return False  # "+", "++": text
        try:
            *mods, last = split_chord(item)
            if not mods:
                return bool(normalize_key(item))  # the whole item must be a key name ("a+" is text)
            return all(normalize_key(m) in MODIFIERS for m in mods) and bool(normalize_key(last))
        except ValueError:
            return False

    target = await S.gate.target(ctx, vm, "input")
    items = [keys] if isinstance(keys, str) else list(keys)
    async with S.gate.audit(target, "vm_send_keys", f"{len(items)} key items"):
        await _require_live_guest(target)
        for item in items:
            if is_key(item):
                await S.computer.press(target.uuid, [item], delay_ms=delay_ms)
            else:
                await S.computer.type_keys(target.uuid, item, delay_ms=delay_ms)
    return _text(f"Sent {len(items)} key item(s) to {target.name}.")


class Action(BaseModel):
    """One step for vm_act. Coordinates are screenshot pixels."""

    action: Literal["click", "double_click", "right_click", "move", "drag", "scroll", "type", "key", "wait", "click_text"]
    x: float | None = None
    y: float | None = None
    to_x: float | None = None
    to_y: float | None = None
    text: str | None = Field(default=None, description="type: text to type; click_text: label to click")
    keys: list[str] | str | None = Field(default=None, description='key: e.g. "ctrl+s" or ["Tab", "Return"]')
    direction: Literal["up", "down", "left", "right"] | None = None
    amount: int | None = None
    seconds: float | None = None
    button: Button = "left"
    modifiers: list[str] | None = None
    submit: bool = False


@_tool(title="Do several actions", annotations=_INPUT, structured_output=False, meta=_CORE)
async def vm_act(ctx: Context, actions: list[Action], vm: str | None = None, screenshot: bool = True) -> CallToolResult:
    """Run several GUI actions in one call and return one screenshot at the end, e.g. click a field, type, press
    Tab, type, press Return. Stops at the first failing step and reports which one. Each step is an object with
    `action` (click, double_click, right_click, move, drag, scroll, type, key, wait, click_text) and its fields
    (x/y, to_x/to_y, text, keys, direction/amount, seconds, button, modifiers, submit)."""

    target = await S.gate.target(ctx, vm, "input")
    done: list[str] = []
    async with S.gate.audit(target, "vm_act", f"{len(actions)} actions: " + ", ".join(a.action for a in actions)[:150]) as span:
        await _require_live_guest(target)
        geometry = await _geometry(target)
        for index, step in enumerate(actions, start=1):
            try:
                kind = step.action
                if kind in {"click", "double_click", "right_click", "move", "scroll"} and kind != "scroll":
                    if step.x is None or step.y is None:
                        raise ValueError(f"{kind} needs x and y")
                if kind in {"click", "double_click", "right_click"}:
                    sx, sy = _point(geometry, step.x, step.y)  # type: ignore[arg-type]
                    await S.computer.click(
                        target.uuid,
                        sx,
                        sy,
                        button="right" if kind == "right_click" else step.button,
                        count=2 if kind == "double_click" else 1,
                        modifiers=step.modifiers or (),
                    )
                elif kind == "move":
                    await S.computer.move(target.uuid, *_point(geometry, step.x, step.y))  # type: ignore[arg-type]
                elif kind == "drag":
                    if None in (step.x, step.y, step.to_x, step.to_y):
                        raise ValueError("drag needs x, y, to_x and to_y")
                    await S.computer.drag(
                        target.uuid,
                        [_point(geometry, step.x, step.y), _point(geometry, step.to_x, step.to_y)],  # type: ignore[arg-type]
                        button=step.button,
                        modifiers=step.modifiers or (),
                    )
                elif kind == "scroll":
                    cx = geometry.shot_width / 2 if step.x is None else step.x
                    cy = geometry.shot_height / 2 if step.y is None else step.y
                    if step.x is not None or step.y is not None:
                        geometry.require_on_grid(cx, cy)
                    await S.computer.scroll(
                        target.uuid,
                        *geometry.to_screen(cx, cy),
                        direction=step.direction or "down",
                        amount=step.amount or 3,
                        modifiers=step.modifiers or (),
                    )
                elif kind == "type":
                    if step.text is None:
                        raise ValueError("type needs text")
                    await _type(target, step.text, "auto", step.submit)
                elif kind == "key":
                    if not step.keys:
                        raise ValueError("key needs keys")
                    await S.computer.press(target.uuid, [step.keys] if isinstance(step.keys, str) else step.keys)
                elif kind == "wait":
                    await asyncio.sleep(max(0.0, min(float(step.seconds or 1.0), FOREGROUND_LIMIT_S)))
                elif kind == "click_text":
                    if not step.text:
                        raise ValueError("click_text needs text")
                    found_in, matches = await _locate_for_click(target, step.text)
                    if not matches:
                        raise ComputerError(f"{step.text!r} is not on screen")
                    await S.computer.click(target.uuid, *found_in.to_screen(*matches[0]["center"]), button=step.button)
                done.append(kind)
                if kind in {"click", "double_click", "right_click", "click_text", "key"}:
                    await asyncio.sleep(0.12)  # let the UI react before the next step
            except Exception as exc:
                reply = await S.gate.reply(
                    target,
                    _step_error(index, step.action, exc, done),
                    screenshot=screenshot,
                    # The error names the grid this step was checked against. The picture
                    # has to be that same grid, not a newly fitted larger screenshot.
                    max_size=(geometry.shot_width, geometry.shot_height),
                )
                reply.is_error = True
                span.ok = False
                span.error = str(exc)
                return reply
    return await S.gate.reply(target, f"Did {len(done)} action(s): {', '.join(done)}.", screenshot=screenshot)


async def _nudge_asleep_display(uuid: str) -> None:
    """Move the pointer when the panel is black, so a resolution read is not the old mode."""

    try:
        black, bright = await S.computer.frame_stats(uuid)
    except Exception:
        return
    if black < 0.98 or bright:
        return
    try:
        info = await S.computer.display_info(uuid, fresh=True)
        await S.computer.move(uuid, max(1, int(info["width"]) // 2), max(1, int(info["height"]) // 2))
        await asyncio.sleep(0.4)
    except Exception:
        return


@_tool(title="Set display resolution", annotations=_CHANGE)
async def vm_set_resolution(ctx: Context, width: int, height: int, vm: str | None = None) -> str:
    """Ask the guest to switch its display to width x height (needs Parallels Tools with dynamic resolution).
    Smaller resolutions make screenshots more legible for agents."""

    if int(width) < 1 or int(height) < 1 or int(width) > 7680 or int(height) > 4320:
        raise ValueError(f"width and height must be between 1 and 7680x4320 (got {int(width)}x{int(height)}).")
    target = await S.gate.target(ctx, vm, "input")
    async with S.gate.audit(target, "vm_set_resolution", f"resolution {width}x{height}"):
        await _require_live_guest(target)
        before = await S.computer.display_info(target.uuid, fresh=True)
        await _nudge_asleep_display(target.uuid)
        await S.native.call("set_resolution", uuid=target.uuid, width=int(width), height=int(height))
        await asyncio.sleep(1.5)
        info = await S.computer.display_info(target.uuid, fresh=True)
        same = (int(info["width"]), int(info["height"])) == (int(before["width"]), int(before["height"]))
        if same and (int(before["width"]) != int(width) or int(before["height"]) != int(height)):
            # An asleep panel keeps reporting the old size after the mode has changed.
            await _nudge_asleep_display(target.uuid)
            await asyncio.sleep(1.5)
            info = await S.computer.display_info(target.uuid, fresh=True)
    same = (int(info["width"]), int(info["height"])) == (int(before["width"]), int(before["height"]))
    if same and (int(before["width"]) != int(width) or int(before["height"]) != int(height)):
        raise RuntimeError(
            f"The guest still reports {info['width']}x{info['height']} after requesting {width}x{height}. "
            "The display was nudged in case it was asleep, and checked again. Take a screenshot to see the size it is showing."
        )
    return f"Requested {width}x{height}; the guest now reports {info['width']}x{info['height']}."


@_tool(title="Sign in to the VM", annotations=_INPUT, structured_output=False)
async def vm_sign_in(
    ctx: Context, vm: str | None = None, submit: bool = True, confirmed_login_screen: bool = False, screenshot: bool = True
) -> CallToolResult:
    """Sign in at the guest's login or lock screen with the password the user stored for this VM.
    You never see the password. It only types when the guest reports a login/lock screen and a password
    prompt is visible; on guests without Parallels Tools, look at a screenshot first and pass
    confirmed_login_screen=true. If the user list needs a choice first, click the user, then call this."""

    target = await S.gate.target(ctx, vm, "signin")
    async with S.gate.audit(target, "vm_sign_in", "sign in with stored password"):
        await _require_live_guest(target)
        result = await S.signin.sign_in(target.uuid, submit=submit, confirmed_login_screen=confirmed_login_screen)
    return await S.gate.reply(target, result["message"], screenshot=screenshot, data={"signed_in": result["signed_in"], "user": result["user"]})


@_tool(title="Type secret into focused field", annotations=_INPUT)
async def vm_type_secret(
    ctx: Context,
    vm: str | None = None,
    kind: Literal["signin", "sudo"] = "signin",
) -> dict[str, Any]:
    """Type the stored password into the focused guest field without exposing the secret. VMBridge stores one
    password per VM (the guest account from vm_set_signin_password or vm_create generate_password), and that
    account's password is also its sudo password. kind="signin" is for a login or lock screen; kind="sudo" is
    for a sudo or polkit prompt and needs a Linux or macOS guest. Prefer vm_run sudo=true for commands."""

    from .secret_ops import type_secret

    target = await S.gate.target(ctx, vm, "input")
    async with S.gate.audit(target, "vm_type_secret", f"type {kind} secret"):
        await _require_live_guest(target)
        await type_secret(S.computer, target.uuid, kind=kind, vms=S.vms)
        return {
            "typed": True,
            "kind": kind,
            "message": f"Typed the stored {kind} password into the focused field.",
        }


@_tool(title="Set sign-in password", annotations=_CHANGE)
async def vm_set_signin_password(
    ctx: Context,
    consent: ManageVmConsent = None,
    vm: str | None = None,
    user: str = "agent",
    password: str | None = None,
    generate: bool = True,
    length: int = 24,
) -> dict[str, Any]:
    """Save or generate a guest sign-in password for a VM. Stored securely and never echoes the secret."""

    from . import credentials, secrets

    target = await S.gate.target(ctx, vm, "manage", consent=consent)
    if password is not None and password.strip():
        # An explicit password always wins over generate.
        pw = password.strip()
        credentials.remember(pw)
    elif generate:
        pw = credentials.generate(length=length)
    else:
        pw = ""
    if not pw:
        raise ValueError("A password or generate=true is required.")
    async with S.gate.audit(target, "vm_set_signin_password", f"set signin password for user {user!r}"):
        await secrets.set_password(target.uuid, user, pw)
        S.gate.policy.update_vm(target.uuid, signin_user=user)
        fp = credentials.fingerprint(pw, target.uuid)
        return {
            "vm_uuid": target.uuid,
            "user": user,
            "has_password": True,
            "fingerprint": fp,
        }


# ---------------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------------


@_tool(title="Run a shell command", annotations=_EXEC, meta=_CORE)
async def vm_run(
    ctx: Context,
    command: str,
    vm: str | None = None,
    admin: bool = False,
    sudo: bool = False,
    cwd: str | None = None,
    env: dict[str, str] | None = None,
    shell: Literal["auto", "bash", "sh", "zsh", "powershell", "cmd"] = "auto",
    timeout_s: float = 50.0,
    background: bool = False,
) -> dict[str, Any]:
    """Run a shell command line in the VM and return its exit code and combined output (last 8000 characters).

    stdout and stderr are merged. stderr is always empty. stdout_truncated is true when that text is not the
    whole output, including when the start was cut and only the tail came back. Linux: bash -l, macOS: zsh -l,
    Windows: PowerShell (shell=cmd for cmd.exe). Runs as the user signed in to the guest desktop, starting in
    their home folder; admin=true runs as root / SYSTEM with no password prompt. sudo=true runs with sudo feeding
    the stored password server-side over stdin. Guest files are created with umask 022. The command is started
    detached. If it finishes within about 45s (or within timeout_s, when that is shorter) the result comes back
    inline and no job record is kept, unless the output was cut, in which case the guest folder stays and the
    result includes the job id. If it is still running and timeout_s is longer than 45s, the call returns a job
    id and the command keeps going. background=true returns that id immediately. Poll vm_job_status. A job runs
    under bash -l (sh without bash) on Linux and macOS and PowerShell on Windows. shell=zsh fails with a clear
    error when zsh is not installed. A timeout of 45s or less stops the command if it is still running and says
    to pass background=true."""

    if sudo:
        from .secret_ops import run_sudo

        target = await S.gate.target(ctx, vm, "exec")
        async with S.gate.audit(target, "vm_run", f"[sudo] {command[:160]}") as span, heartbeat(ctx, "Running sudo command"):
            res = await run_sudo(S.guest, target.uuid, command, cwd=cwd, env=env, shell=shell, timeout=timeout_s)
            res["vm"] = target.name
            span.note(res)
            return res

    target = await S.gate.target(ctx, vm, "admin" if admin else "exec")
    if background:
        async with S.gate.audit(target, "vm_run", ("[admin] " if admin else "") + f"background: {command[:120]}") as span:
            try:
                info = await S.jobs.start(target.uuid, command, admin=admin, cwd=cwd, env=env, budget_s=FOREGROUND_LIMIT_S)
            except JobStartTimeout as exc:
                payload = {
                    "background": True,
                    "auto_background": False,
                    "ok": False,
                    "job": exc.info.model_dump(),
                    "next": f"vm_job_status(job_id='{exc.info.id}')",
                    "note": str(exc),
                    "stderr": str(exc),
                    "stdout": "",
                }
                span.note(payload)
                return payload
            payload = {
                "background": True,
                "auto_background": False,
                "ok": True,
                "job": info.model_dump(),
                "next": f"vm_job_status(job_id='{info.id}')",
            }
            span.note(payload)
        return payload
    async with S.gate.audit(target, "vm_run", ("[admin] " if admin else "") + command[:160]) as span, heartbeat(ctx, "Running command"):
        payload = await S.jobs.run_bounded(
            target.uuid,
            command,
            admin=admin,
            cwd=cwd,
            env=env,
            shell=shell,
            timeout_s=float(timeout_s),
            handoff_after_s=HANDOFF_AFTER_S,
        )
        payload["vm"] = target.name
        hint = None if payload.get("ok") else apt_lock_hint(payload.get("stdout"), payload.get("stderr"))
        if hint:
            payload["note"] = join_note(payload.get("note") or "", hint)
        span.note(payload)
    return payload


@_tool(title="Execute a program (argv)", annotations=_EXEC)
async def vm_exec(
    ctx: Context,
    command: list[str],
    vm: str | None = None,
    user: str | None = None,
    admin: bool = False,
    timeout_s: float = 50.0,
) -> GuestExecResult:
    """Run one program with an exact argument vector (no shell interpretation of the arguments), e.g.
    ["git", "status"]. As the signed-in user by default; admin=true runs as root / SYSTEM. `user` runs it as another
    guest account; switching accounts goes through root, so it needs administrator commands to be allowed."""

    # Becoming an arbitrary account is a root-level act (runuser / sudo / --user).
    target = await S.gate.target(ctx, vm, "admin" if (admin or user) else "exec")
    label = "[admin] " if admin else (f"[as {user}] " if user else "")
    async with S.gate.audit(target, "vm_exec", label + " ".join(command)[:160]) as span, heartbeat(ctx, "Running program"):
        capped, note = foreground_timeout(timeout_s)
        result = await S.guest.execute(target.uuid, command, user=user, admin=admin, timeout=capped)
        if note:
            result = result.model_copy(update={"note": (note + " " + (result.note or "")).strip()})
        hint = None if result.ok else apt_lock_hint(result.stdout, result.stderr)
        if hint:
            result = result.model_copy(update={"note": join_note(result.note or "", hint)})
        result = result.model_copy(update={"vm": target.name})
        span.note(result)
    return result


@_tool(title="Background job status", annotations=_READ)
async def vm_job_status(ctx: Context, job_id: str, offset: int | None = None, max_bytes: int = 32768) -> JobStatus:
    """State (running / exited), exit code and output of a background job from vm_run(background=true). Without
    `offset` it returns the latest output, starting at a line boundary. `max_bytes` may be as small as 1
    (and at most 1000000). Pass the returned next_offset to read on from there. `reason` explains a job whose
    guest folder is gone."""

    info = S.jobs.get(job_id)
    target = await S.gate.target(ctx, info.uuid, "exec", read_only=True)
    async with S.gate.audit(target, "vm_job_status", f"job {job_id}"):
        return await S.jobs.status(job_id, offset=offset, max_bytes=max(1, min(int(max_bytes), 1_000_000)))


@_tool(title="Stop a background job", annotations=_EXEC)
async def vm_job_stop(ctx: Context, job_id: str, force: bool = False) -> dict[str, Any]:
    """Stop a background job (SIGTERM to its process group; force=true sends SIGKILL / taskkill /F)."""

    info = S.jobs.get(job_id)
    target = await S.gate.target(ctx, info.uuid, "exec")
    async with S.gate.audit(target, "vm_job_stop", f"stop job {job_id}"):
        return await S.jobs.stop(job_id, force=force)


@_tool(title="List background jobs", annotations=_READ)
async def vm_job_list(ctx: Context, vm: str | None = None, limit: int = 50, offset: int = 0) -> dict[str, Any]:
    """Background jobs started with vm_run, newest last within this page.

    limit defaults to 50 (at most 100). offset skips that many of the newest jobs. The call stays under 40s:
    jobs the guest does not answer for come back as state unknown instead of blocking the list. total is every
    record on the Mac; more is true when another page exists. partial means some states were not checked."""

    target = await S.gate.target(ctx, vm, "exec", read_only=True)
    async with S.gate.audit(target, "vm_job_list", f"list jobs limit={int(limit)} offset={int(offset)}"):
        page = await S.jobs.summarize(target.uuid, limit=limit, offset=offset, budget_s=JOB_LIST_BUDGET_S)
    page["jobs"] = [job.model_dump() for job in page["jobs"]]
    page["vm"] = target.name
    return page


@_tool(title="Prune old background jobs", annotations=_CHANGE)
async def vm_job_prune(
    ctx: Context,
    vm: str | None = None,
    older_than_hours: float = 24,
    job_id: str | None = None,
    job_ids: list[str] | None = None,
) -> dict[str, Any]:
    """Remove background-job records. Pass job_id or job_ids to remove those records.

    A job that is still running is kept. If the guest does not answer, the Mac record is still removed.
    Without ids, records older than older_than_hours are removed the same way. The guest folder is left in place."""

    target = await S.gate.target(ctx, vm, "exec")
    ids = [item for item in [*(job_ids or []), *([job_id] if job_id else [])] if item]
    label = "prune " + ", ".join(ids) if ids else f"prune jobs older than {older_than_hours:g}h"
    async with S.gate.audit(target, "vm_job_prune", label[:160]):
        return await S.jobs.prune(older_than_hours=older_than_hours, uuid=target.uuid, job_ids=ids or None)


# ---------------------------------------------------------------------------------
# Files and clipboard
# ---------------------------------------------------------------------------------


@_tool(title="Read a file in the VM", annotations=_READ)
async def vm_read_file(ctx: Context, path: str, vm: str | None = None, offset: int = 0, max_bytes: int = 262144, admin: bool = False) -> FileReadResult:
    """Read a guest file (text comes back as UTF-8; binary as base64). For large files read in chunks with
    offset/max_bytes and continue at offset + bytes_read until eof."""

    target = await S.gate.target(ctx, vm, "admin" if admin else "files", read_only=True)
    async with S.gate.audit(target, "vm_read_file", f"read {path}"):
        result = await S.files.read(target.uuid, path, offset=offset, max_bytes=max_bytes, admin=admin)
    return result.model_copy(update={"vm": target.name})


@_tool(title="Write a file in the VM", annotations=_EXEC)
async def vm_write_file(
    ctx: Context,
    path: str,
    content: str,
    vm: str | None = None,
    append: bool = False,
    encoding: Literal["text", "base64"] = "text",
    admin: bool = False,
) -> FileWriteResult:
    """Create or overwrite (or append to) a guest file, creating parent folders. encoding=base64 for binary data.
    Files are owned by the signed-in user unless admin=true."""

    target = await S.gate.target(ctx, vm, "admin" if admin else "files")
    if encoding == "base64":
        import base64 as _b64
        import binascii

        try:
            data: str | bytes = _b64.b64decode(content, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise ValueError("content is not valid base64. Pass encoding=text for plain text.") from exc
    else:
        data = content
    nbytes = len(data) if isinstance(data, bytes) else len(data.encode("utf-8"))
    async with S.gate.audit(target, "vm_write_file", f"{'append' if append else 'write'} {path} ({byte_count(nbytes)})"):
        result = await S.files.write(target.uuid, path, data, append=append, admin=admin)
    return result.model_copy(update={"vm": target.name})


@_tool(title="List a folder in the VM", annotations=_READ)
async def vm_list_dir(ctx: Context, path: str, vm: str | None = None, limit: int = 500, admin: bool = False) -> DirListing:
    """List a guest directory: name, type (file/dir/link), size and modification time."""

    target = await S.gate.target(ctx, vm, "admin" if admin else "files", read_only=True)
    async with S.gate.audit(target, "vm_list_dir", f"list {path}"):
        result = await S.files.list_dir(target.uuid, path, limit=limit, admin=admin)
    return result.model_copy(update={"vm": target.name})


@_tool(title="Copy from the Mac into the VM", annotations=_EXEC)
async def vm_copy_to_guest(
    ctx: Context,
    host_path: str | None = None,
    guest_path: str | None = None,
    vm: str | None = None,
    admin: bool = False,
    timeout_s: float = 600.0,
    copy_id: str | None = None,
) -> FileTransferResult:
    """Copy a file or folder from the Mac into the VM (cp -R semantics: guest_path becomes the copy). Only for
    agents on the Mac. A copy that is still going after about 45s returns copy_id; pass that copy_id alone to poll
    (the id is enough; vm is optional). The copy stops if the server restarts. Mac-to-guest bytes go through
    prlctl's standard input, about a few MB/s, so a multi-gigabyte file is polled and is not cut off at 10 minutes.
    A shared folder is faster when one is already set up. The file is written under a temporary name and renamed
    into place, so a failed copy does not leave a partial at guest_path."""

    if copy_id:
        record = S.transfer.peek(copy_id)
        target = await S.gate.target(ctx, record.uuid, "admin" if admin else "files")
    else:
        target = await S.gate.target(ctx, vm, "admin" if admin else "files")
    _require_mac(target, "Reading files from the Mac")
    if not copy_id and (not host_path or not guest_path):
        raise ValueError("vm_copy_to_guest needs host_path and guest_path, or copy_id from a copy that is still running.")
    summary = f"copy {copy_id}" if copy_id else f"{host_path} -> {guest_path}"
    async with S.gate.audit(target, "vm_copy_to_guest", summary), heartbeat(ctx, "Copying"):
        result = await S.transfer.copy_to_guest(
            target.uuid,
            host_path or "",
            guest_path or "",
            admin=admin,
            timeout=float(timeout_s),
            copy_id=copy_id,
            display_name=target.name,
            on_finished=None if copy_id else _log_copy_finished(target, "vm_copy_to_guest", summary),
        )
        return result.model_copy(update={"vm": target.name})


@_tool(title="Copy from the VM to the Mac", annotations=_EXEC)
async def vm_copy_from_guest(
    ctx: Context,
    guest_path: str | None = None,
    host_path: str | None = None,
    vm: str | None = None,
    admin: bool = False,
    timeout_s: float = 600.0,
    copy_id: str | None = None,
) -> FileTransferResult:
    """Copy a guest file or folder to a path on the Mac (cp -R semantics). Agents inside a VM: use vm_send_to_mac.

    A copy that is still going after about 45s returns copy_id; pass that copy_id alone to poll. The copy stops if the
    server restarts. A missing guest path says so, instead of a raw tar error. A background copy is not cut off at
    the 600s default."""

    if copy_id:
        record = S.transfer.peek(copy_id)
        target = await S.gate.target(ctx, record.uuid, "admin" if admin else "files", read_only=True)
    else:
        target = await S.gate.target(ctx, vm, "admin" if admin else "files", read_only=True)
    _require_mac(target, "Writing to arbitrary paths on the Mac")
    if not copy_id and (not guest_path or not host_path):
        raise ValueError("vm_copy_from_guest needs guest_path and host_path, or copy_id from a copy that is still running.")
    summary = f"copy {copy_id}" if copy_id else f"{guest_path} -> {host_path}"
    async with S.gate.audit(target, "vm_copy_from_guest", summary), heartbeat(ctx, "Copying"):
        result = await S.transfer.copy_from_guest(
            target.uuid,
            guest_path or "",
            host_path or "",
            admin=admin,
            timeout=float(timeout_s),
            copy_id=copy_id,
            display_name=target.name,
            on_finished=None if copy_id else _log_copy_finished(target, "vm_copy_from_guest", summary),
        )
        return result.model_copy(update={"vm": target.name})


@_tool(title="Send a file to the user's Mac", annotations=_EXEC)
async def vm_send_to_mac(ctx: Context, guest_path: str, vm: str | None = None, admin: bool = False) -> dict[str, Any]:
    """Hand a guest file or folder to the user: it is copied to ~/Downloads/From VMs/<VM name>/ on the Mac (never
    overwriting). Works for agents inside the VM too."""

    target = await S.gate.target(ctx, vm, "admin" if admin else "files", read_only=True)
    dest = outbox_target(target.name, guest_path, create=False)
    async with S.gate.audit(target, "vm_send_to_mac", f"send {guest_path}"):
        result = await S.transfer.copy_from_guest(
            target.uuid, guest_path, str(dest), admin=admin, timeout=600.0,
            on_finished=_log_copy_finished(target, "vm_send_to_mac", f"send {guest_path}"),
        )
    payload: dict[str, Any] = {"saved_to": str(dest), "bytes": result.bytes, "complete": result.complete}
    if result.background:
        payload.update(background=True, copy_id=result.copy_id, message=result.message)
    return payload


@_tool(title="List or focus windows", annotations=_INPUT)
async def vm_windows(
    ctx: Context,
    vm: str | None = None,
    focus_app: str | None = None,
    focus_title: str | None = None,
    focus_id: str | None = None,
) -> dict[str, Any]:
    """List the guest's windows (app, title, whether it is focused, id).

    Pass focus_app, focus_title, or focus_id (the id from a previous listing) to raise one, then the list is
    read again. Needs Parallels Tools. Linux needs wmctrl (`sudo apt install wmctrl`) and a logged-in
    desktop session; otherwise the error says which and how to install wmctrl. On macOS, focus_id is a window index and needs
    focus_app. On Windows this runs as SYSTEM, so it needs administrator commands to be allowed."""

    changing = any(value and str(value).strip() for value in (focus_app, focus_title, focus_id))
    target = await S.gate.target(ctx, vm, "exec", read_only=not changing)
    summary = "list windows" if not changing else "focus " + ", ".join(
        part for part in (focus_app, focus_title, focus_id) if part
    )
    async with S.gate.audit(target, "vm_windows", summary[:160]):
        return await guest_windows(S.guest, target.uuid, focus_app=focus_app, focus_title=focus_title, focus_id=focus_id)


@_tool(title="Open an app or URL", annotations=_EXEC)
async def vm_open(
    ctx: Context,
    target: str,
    vm: str | None = None,
    kind: Literal["auto", "app", "url"] = "auto",
) -> dict[str, Any]:
    """Launch an application or open a URL in the guest (open -a / xdg-open / Start-Process).

    kind=auto treats a value with a scheme (https://<url>) as a URL and anything else as an app name. The app
    name is not a shell command. Linux app names are an executable on PATH or a gtk-launch .desktop id.
    Needs Parallels Tools; on Windows it needs administrator commands."""

    vm_target = await S.gate.target(ctx, vm, "exec")
    async with S.gate.audit(vm_target, "vm_open", f"open {target[:120]}"):
        return await open_target(S.guest, vm_target.uuid, target, kind=kind)


@_tool(title="Find files by name", annotations=_READ)
async def vm_find_files(
    ctx: Context,
    name: str,
    vm: str | None = None,
    root: str | None = None,
    limit: int = 40,
    exact: bool = False,
) -> dict[str, Any]:
    """Search the guest for files whose name matches (home folder, or root). Not a full-text search.

    exact=false wraps the name as a contains-match unless you already included * or ?. At most `limit`
    paths (200 max), six folders deep. name is a file name, not a path. Needs Parallels Tools; on Windows
    it needs administrator commands, and then it searches SYSTEM's profile unless you pass root."""

    vm_target = await S.gate.target(ctx, vm, "exec", read_only=True)
    async with S.gate.audit(vm_target, "vm_find_files", f"find {name[:80]}"):
        return await find_guest_files(S.guest, vm_target.uuid, name, root=root, limit=limit, exact=exact)


@_tool(title="Guest clipboard", annotations=_INPUT)
async def vm_clipboard(ctx: Context, vm: str | None = None, text: str | None = None) -> dict[str, Any]:
    """Read the guest clipboard, or set it when `text` is given. Careful: with Parallels clipboard sharing on, the
    Mac's clipboard follows the guest's, so setting it also replaces what the user copied on the Mac (vm_status
    shows shared_clipboard). Linux uses wl-clipboard, xclip or xsel, or GTK when none is installed, and needs a
    logged-in desktop session; otherwise the error says which and how to install the package. Windows guests: commands run as SYSTEM, whose clipboard is not the signed-in user's."""

    target = await S.gate.target(ctx, vm, "clipboard", read_only=text is None)
    if text is None:
        async with S.gate.audit(target, "vm_clipboard", "read clipboard"):
            return {"text": await S.clipboard.get(target.uuid)}
    async with S.gate.audit(target, "vm_clipboard", f"set clipboard ({len(text)} chars)"):
        method = await S.clipboard.set(target.uuid, text)
    return {"set": True, "method": method}


# ---------------------------------------------------------------------------------
# Power
# ---------------------------------------------------------------------------------


async def _power(ctx: Context, vm: str | None, action: str, call, before=None, *, audited: bool = True) -> VmOperationResult:
    target = await S.gate.target(ctx, vm, "power")
    if target.scope.kind == "inside" and action in {"stop", "suspend", "kill", "pause"}:
        raise AgentControlError("An agent inside a VM can restart it, but not shut it down, suspend or pause it.")
    if before is not None:
        await before(target)

    async def run() -> VmOperationResult:
        result = await call(target.uuid)
        if action in {"stop", "restart", "kill"}:
            S.computer.forget(target.uuid)
            try:
                await S.native.call("forget", uuid=target.uuid)
            except Exception:
                pass
            # A graceful stop that is still running leaves a Tools install in progress.
            # Restart, and a stop that actually finished, end it.
            if result.ok:
                S.guest.clear_tools_install(target.uuid)
        return result.model_copy(update={"vm": target.name})

    if not audited:
        return await run()
    async with S.gate.audit(target, f"vm_{action}", action) as span:
        result = await run()
        span.note(result)
        return result


@_tool(title="Start VM", annotations=_POWER)
async def vm_start(ctx: Context, vm: str | None = None, wait: bool = False, until_ip: bool = False, timeout_s: float = 180.0) -> VmOperationResult:
    """Start (or resume) a VM. wait=true also waits until Parallels Tools answers commands.

    until_ip=true (implies waiting) also waits for a usable IPv4 address. Link-local 169.254.x.x and IPv6 do not count."""

    target = await S.gate.target(ctx, vm, "power")
    async with S.gate.audit(target, "vm_start", "start") as span:
        result = await _power(ctx, vm, "start", S.lifecycle.ensure_running, audited=False)
        if wait or until_ip:
            from .prl import PrlTimeoutError

            capped, note = foreground_timeout(timeout_s)
            async with heartbeat(ctx, "Waiting for the guest"):
                try:
                    ready = await S.lifecycle.wait_ready(result.uuid, timeout=capped, until_ip=until_ip)
                except PrlTimeoutError as exc:
                    if note and "did not answer" in str(exc):
                        result = result.model_copy(update={
                            "action": "wait_ready",
                            "message": (
                                f"Still waiting. {exc} {note} "
                                f"About {float(timeout_s) - capped:.0f}s of the original wait is left. Call vm_start again with wait=true."
                            ),
                        })
                        span.note(result)
                        return result
                    raise
            message = result.message.rstrip()
            if message.endswith((".", "!", "?")):
                message = f"{message} Guest is ready"
            else:
                message = f"{message}; guest is ready"
            if ready.ip_address:
                message += f" at {ready.ip_address}"
            result = result.model_copy(update={"message": message, "ip_address": ready.ip_address})
        span.note(result)
        return result


@_tool(title="Shut down VM", annotations=_DESTRUCTIVE)
async def vm_stop(ctx: Context, vm: str | None = None, force: bool = False, approval: StopApproval = None) -> VmOperationResult:
    """Shut the VM down gracefully (like pressing the power button; a Linux or macOS guest with nobody signed in is
    shut down from inside its OS, which is faster). force=true pulls the plug (unsaved work in the guest is lost). When this VM asks before destructive actions, a force stop waits for the person to allow it.
    When it snapshots before agent changes, that snapshot is taken after approval and the plug is not pulled if
    the snapshot fails."""

    async def before(target: Target) -> None:
        if force:
            S.gate.require_destructive_approval(target, approval, "force stop")
            await S.gate.checkpoint_before_destructive(target, "force stop")

    return await _power(ctx, vm, "kill" if force else "stop", lambda u: S.lifecycle.stop(u, force=force), before=before)


@_tool(title="Suspend VM", annotations=_POWER)
async def vm_suspend(ctx: Context, vm: str | None = None) -> VmOperationResult:
    """Suspend the VM to disk, keeping open apps; vm_resume continues."""

    return await _power(ctx, vm, "suspend", S.lifecycle.suspend)


@_tool(title="Resume VM", annotations=_POWER)
async def vm_resume(ctx: Context, vm: str | None = None) -> VmOperationResult:
    """Resume a suspended or paused VM."""

    return await _power(ctx, vm, "resume", S.lifecycle.resume)


@_tool(title="Pause VM", annotations=_POWER)
async def vm_pause(ctx: Context, vm: str | None = None) -> VmOperationResult:
    """Freeze the guest (Parallels pause). This does not pause agents. vm_resume continues. An agent inside
    the VM cannot pause it."""

    return await _power(ctx, vm, "pause", S.lifecycle.pause)


@_tool(title="Restart VM", annotations=_DESTRUCTIVE)
async def vm_restart(ctx: Context, vm: str | None = None) -> VmOperationResult:
    """Restart the guest OS. When this VM snapshots before agent changes, that snapshot is taken first and the
    restart does not run if the snapshot fails."""

    async def before(target: Target) -> None:
        await S.gate.checkpoint_before_destructive(target, "restart")

    return await _power(ctx, vm, "restart", S.lifecycle.restart, before=before)


@_tool(title="Recent agent actions", annotations=_READ)
async def vm_log(ctx: Context, vm: str | None = None, limit: int = 40) -> dict[str, Any]:
    """Recent actions agents took on this VM. Summaries only: typed text and passwords are not stored.

    The same log the app's Activity screen and `vmbridge log` show (`parallels-pro-mcp log` is the same command). An agent inside a VM only sees
    its own VM."""

    target = await S.gate.target(ctx, vm, "screen", read_only=True)
    capped = max(1, min(int(limit), 200))
    events = S.log.read(limit=capped, vm=target.uuid)
    return {"vm": target.name, "events": events}


@_tool(title="Wait until the guest answers", annotations=_READ)
async def vm_wait_ready(ctx: Context, vm: str | None = None, timeout_s: float = 300.0, until_ip: bool = False) -> VmOperationResult:
    """Poll until Parallels Tools in the guest runs commands (after start, restart or resume).

    until_ip=true also waits for a usable IPv4 address and returns it as ip_address. Link-local 169.254.x.x and
    IPv6 do not count. One deadline covers both waits. A stopped, paused, or suspended VM fails immediately
    with that state; this tool does not start it. A timeout names the Parallels state. It mentions
    vm_install_tools only when the VM is running and Tools never answered."""

    target = await S.gate.target(ctx, vm, "exec", read_only=True)
    from .prl import PrlTimeoutError

    capped, note = foreground_timeout(timeout_s, floor=0.1)
    async with S.gate.audit(target, "vm_wait_ready", f"wait until ready timeout={capped:.0f}s") as span, heartbeat(ctx, "Waiting for the guest"):
        try:
            ready = await S.lifecycle.wait_ready(target.uuid, timeout=capped, until_ip=until_ip)
            ready = ready.model_copy(update={"vm": target.name})
            span.note(ready)
            return ready
        except PrlTimeoutError as exc:
            if note and "did not answer" in str(exc):
                waiting = VmOperationResult(
                    vm=target.name,
                    uuid=target.uuid,
                    action="wait_ready",
                    message=(
                        f"Still waiting. {exc} {note} "
                        f"About {float(timeout_s) - capped:.0f}s of the original wait is left. Call vm_wait_ready again."
                    ),
                )
                span.note(waiting)
                return waiting
            raise


# ---------------------------------------------------------------------------------
# Snapshots
# ---------------------------------------------------------------------------------


@_tool(title="List snapshots", annotations=_READ)
async def snapshot_list(ctx: Context, vm: str | None = None) -> list[Snapshot]:
    """Snapshots of a VM (id, name, date, which one is current)."""

    target = await S.gate.target(ctx, vm, "snapshot")
    return await S.snapshots.list(target.uuid)


@_tool(title="Take a snapshot", annotations=_CHANGE)
async def snapshot_create(ctx: Context, name: str, vm: str | None = None, description: str | None = None, confirm: bool = True) -> SnapshotOperationResult:
    """Save the VM's current state (works while it runs) so you can roll back with snapshot_revert. Do this before
    risky changes."""

    target = await S.gate.target(ctx, vm, "snapshot")
    async with S.gate.audit(target, "snapshot_create", f"snapshot {name!r}"), heartbeat(ctx, "Taking snapshot"):
        created = await S.snapshots.create(target.uuid, name, description)
        return created.model_copy(update={"vm": target.name})


@_tool(title="Revert to a snapshot", annotations=_DESTRUCTIVE)
async def snapshot_revert(
    ctx: Context,
    confirm: bool,
    vm: str | None = None,
    snapshot: str | None = None,
    approval: RevertApproval = None,
) -> SnapshotOperationResult:
    """Roll the VM back to a snapshot (name or id; newest when omitted). Everything since is lost; call with
    confirm=true. A note is added to agent_notes so the next agent knows the rollback happened. When this VM asks
    before destructive actions, the person has to allow this revert. When it snapshots before agent changes, that
    checkpoint is taken after approval and the revert does not run if the snapshot fails. The revert restarts the
    guest session: call vm_wait_ready before vm_run or vm_exec. Settings changed after the snapshot (isolation,
    clipboard sharing) go back to the snapshot's; apply them again if you still need them."""

    if not confirm:
        err = ValueError("snapshot_revert discards everything since the snapshot; call it with confirm=true")
        S.gate.record_denied(ctx, vm, "snapshot_revert", err)
        raise err
    target = await S.gate.target(ctx, vm, "snapshot")
    S.gate.require_destructive_approval(target, approval, "revert to a snapshot")
    # The undo point for the revert itself. A failure here must not revert.
    await S.gate.checkpoint_before_destructive(target, "snapshot revert")
    label = snapshot
    if not label:
        try:
            snaps = await S.snapshots.list(target.uuid)
            newest = max(snaps, key=lambda item: item.date or "") if snaps else None
            label = newest.name if newest else "the newest snapshot"
        except Exception:
            label = "the newest snapshot"
    async with S.gate.audit(target, "snapshot_revert", f"revert to {label}"), heartbeat(ctx, "Reverting"):
        result = await S.snapshots.revert(target.uuid, snapshot)
        S.computer.forget(target.uuid)
        S.guest.clear_tools_install(target.uuid)
        forget = getattr(S.guest, "forget_session", None)
        if forget is not None:
            forget(target.uuid)
        else:
            sessions = getattr(S.guest, "_sessions", None)
            if isinstance(sessions, dict):
                sessions.pop(target.uuid, None)
        await S.native.call("forget", uuid=target.uuid)
        notes = [REVERT_NOTE]
        try:
            detail = await S.vms.status(target.uuid)
            if isolation_setting(detail.home_path):
                notes.append(REVERT_ISOLATED_NOTE)
        except Exception:
            pass
        message = result.message
        for extra in notes:
            message = join_note(message, extra)
        result = result.model_copy(update={"message": message})
    agent_notes_store.add_note(
        target.uuid,
        f"VM was reverted to snapshot {label} ({result.snapshot_id}) at "
        f"{datetime.now(timezone.utc).isoformat(timespec='seconds')}. Work done after that snapshot is gone.",
        author=target.scope.label,
        kind="revert",
    )
    return result.model_copy(update={"vm": target.name})


@_tool(title="Delete a snapshot", annotations=_DESTRUCTIVE)
async def snapshot_delete(ctx: Context, snapshot: str, confirm: bool, consent: ManageVmConsent, vm: str | None = None, delete_children: bool = False) -> SnapshotOperationResult:
    """Permanently delete a snapshot to free disk space (needs 'manage all VMs'). Call with confirm=true."""

    # The global switch is the thing the agent has to change. Say so before the confirm check,
    # and before looking the VM up, so a refused call does not depend on the VM existing.
    if not S.gate.policy.load().manage_all_vms:
        err = AgentControlError(
            "Managing VMs (create, clone, delete, reconfigure, delete snapshots) needs the global "
            "switch 'Let agents on this Mac manage all VMs'. Ask the user to turn it on in "
            "VMBridge › Settings › AI Agents, or to run: vmbridge agent manage-all on"
        )
        S.gate.record_denied(ctx, vm, "snapshot_delete", err)
        raise err
    if not confirm:
        err = ValueError("snapshot_delete permanently deletes snapshot storage; call it with confirm=true")
        S.gate.record_denied(ctx, vm, "snapshot_delete", err)
        raise err
    target = await S.gate.target(ctx, vm, "manage", consent=consent)
    async with S.gate.audit(target, "snapshot_delete", f"delete snapshot {snapshot!r}"):
        return await S.snapshots.delete(target.uuid, snapshot, delete_children=delete_children)


@_tool(title="Agent notes", annotations=_CHANGE)
async def agent_notes(
    ctx: Context,
    vm: str | None = None,
    add: str | None = None,
    limit: int = 20,
    clear: bool = False,
    delete: str | None = None,
) -> dict[str, Any]:
    """Notes about a VM kept on the Mac, so they survive snapshot reverts ("a message from the future"). Read them
    when you start; `add` leaves one for later (e.g. what you changed, what to try next). delete removes one note
    by its id (or its timestamp, for older notes). clear=true deletes every note for this VM."""

    if clear and (delete or add):
        raise ValueError("clear deletes every note. Call it on its own.")
    target = await S.gate.target(ctx, vm, "screen")
    payload: dict[str, Any] = {"vm": target.name}
    if delete:
        payload["deleted"] = agent_notes_store.delete_note(target.uuid, delete)
        S.log.record(
            source=target.scope.label, client=target.client, action="agent_notes",
            summary=f"delete note {delete}", ok=True, vm_uuid=target.uuid, vm_name=target.name,
        )
    if clear:
        payload["cleared"] = agent_notes_store.delete_notes(target.uuid)
        S.log.record(
            source=target.scope.label, client=target.client, action="agent_notes",
            summary="delete every note", ok=True, vm_uuid=target.uuid, vm_name=target.name,
        )
    if add:
        payload["added"] = agent_notes_store.add_note(target.uuid, add, author=target.client or target.scope.label)
        S.log.record(
            source=target.scope.label, client=target.client, action="agent_notes",
            summary="add note", ok=True, vm_uuid=target.uuid, vm_name=target.name,
        )
    payload["notes"] = agent_notes_store.read_notes(target.uuid, limit=limit)
    return payload


# ---------------------------------------------------------------------------------
# Managing VMs (global "manage all VMs" switch)
# ---------------------------------------------------------------------------------


@_tool(title="Clone VM", annotations=_CHANGE)
async def vm_clone(ctx: Context, name: str, consent: ManageVmConsent, vm: str | None = None, linked: bool = True, dst: str | None = None) -> CloneResult:
    """Clone a VM (linked clones take seconds and share the base disk). Handy as a throwaway sandbox."""

    target = await S.gate.target(ctx, vm, "manage", consent=consent)
    await _refuse_while_stopping(target.uuid)
    async with S.gate.audit(target, "vm_clone", f"clone as {name!r}"):
        return await S.manage.clone(target.uuid, name, linked=linked, dst=dst)


async def _refuse_while_stopping(uuid: str) -> None:
    """Clone and ephemeral runs cannot proceed while a graceful vm_stop is still finishing."""

    note_for = getattr(S.lifecycle, "stopping_note", None)
    note = await note_for(uuid) if note_for is not None else None
    if note:
        raise RuntimeError(note)


@_tool(title="Delete VM", annotations=_DESTRUCTIVE)
async def vm_delete(ctx: Context, consent: ManageVmConsent = None, confirm: bool = False, vm: str | None = None, permanently: bool = False) -> DeleteResult:
    """Delete a stopped or suspended VM. Call with confirm=true.

    By default the VM is unregistered in Parallels and its bundle folder is moved into the macOS Trash
    (``~/.Trash``). That is the same Trash as in Finder: it is not erased immediately. To bring the VM back,
    open Trash, drag the ``.pvm`` bundle out (for example onto ``~/Parallels``), then double-click it to register
    it again in Parallels. Use ``permanently=true`` only when the bundle and disks should be removed for good
  (``prlctl delete``); that cannot be undone from Trash."""

    if not S.gate.policy.load().manage_all_vms:
        err = AgentControlError(
            "Managing VMs (create, clone, delete, reconfigure, delete snapshots) needs the global "
            "switch 'Let agents on this Mac manage all VMs'. Ask the user to turn it on in "
            "VMBridge › Settings › AI Agents, or to run: vmbridge agent manage-all on"
        )
        S.gate.record_denied(ctx, vm, "vm_delete", err)
        raise err
    target = await S.gate.target(ctx, vm, "manage", consent=consent)
    if not confirm:
        err = ValueError("vm_delete removes the VM; call it with confirm=true to proceed.")
        S.gate.record_denied(ctx, vm, "vm_delete", err, vm_uuid=target.uuid)
        raise err
    async with S.gate.audit(target, "vm_delete", "delete permanently" if permanently else "move to Trash"):
        if permanently:
            res = await S.manage.delete(target.uuid, confirm=True)
        else:
            res = await move_vm_to_trash(S.vms, target.uuid)
        from .cleanup import purge
        await purge(target.uuid, policy=S.gate.policy)
        return res


@_tool(title="Change VM settings", annotations=_CHANGE)
async def vm_configure(
    ctx: Context,
    consent: ManageVmConsent,
    vm: str | None = None,
    name: str | None = None,
    description: str | None = None,
    cpus: int | None = None,
    memory_mb: int | None = None,
    network: Literal["shared", "bridged", "host-only"] | None = None,
    shared_clipboard: Literal["on", "off", "host-to-guest", "guest-to-host"] | None = None,
    isolate: bool | None = None,
    startup_view: Literal["same", "window", "coherence", "fullscreen", "modality", "headless"] | None = None,
    autostart: Literal["off", "open-window", "start-app", "start-host", "user-login"] | None = None,
) -> ConfigureResult:
    """Change VM settings. Name, network, clipboard sharing, isolation (cut the VM off from the Mac's folders,
    clipboard and devices) and startup view apply while it runs; CPUs and memory need it shut down. While a VM is
    isolated, VMBridge refuses guest commands (vm_run, vm_exec and the file tools) until isolate=false, including
    before a restart. Only screen tools work. To run untrusted code with commands, take a snapshot, set shared_clipboard=off and
    remove shared folders instead, then revert. A snapshot revert puts isolation back to the snapshot's setting."""

    target = await S.gate.target(ctx, vm, "manage", consent=consent)
    async with S.gate.audit(target, "vm_configure", "configure"):
        return await configure_vm(
            S.vms, target.uuid, name=name, description=description, cpus=cpus, memory_mb=memory_mb, network=network,
            shared_clipboard=shared_clipboard, isolate=isolate, startup_view=startup_view, autostart=autostart,
        )


@_tool(title="Headless mode", annotations=_CHANGE)
async def vm_set_headless(ctx: Context, consent: ManageVmConsent, vm: str | None = None, enabled: bool = True) -> HeadlessResult:
    """Start the VM without a window from now on (enabled=true) or with one (false)."""

    target = await S.gate.target(ctx, vm, "manage", consent=consent)
    async with S.gate.audit(target, "vm_set_headless", f"headless={enabled}"):
        return await S.manage.set_headless(target.uuid, enabled=enabled)


@_tool(title="Network conditions", annotations=_CHANGE)
async def vm_set_network_condition(ctx: Context, consent: ManageVmConsent = None, vm: str | None = None, profile: str | None = None) -> NetworkConditionResult:
    """Read the current network profile, or simulate a bad network: edge, dsl, 3g, 100-percent-loss, very-bad-net, wifi; 'off' restores it."""

    target = await S.gate.target(ctx, vm, "manage", consent=consent)
    summary = "read network condition" if profile is None else f"network profile {profile}"
    async with S.gate.audit(target, "vm_set_network_condition", summary):
        return await S.manage.set_network_condition(target.uuid, profile=profile)


@_tool(title="Share a Mac folder with the VM", annotations=_CHANGE)
async def vm_share_folder(ctx: Context, name: str, host_path: str, consent: ManageVmConsent, vm: str | None = None, mode: Literal["ro", "rw"] = "rw", description: str | None = None) -> SharedFolderResult:
    """Make a Mac folder visible in the VM (Linux: /media/psf/<name>, Windows: \\\\Mac\\<name>, macOS: in Finder),
    read-only or read-write. Applies while the VM runs."""

    target = await S.gate.target(ctx, vm, "manage", consent=consent)
    async with S.gate.audit(target, "vm_share_folder", f"share {host_path} as {name} ({mode})"):
        return await S.sharing.share_folder(target.uuid, name, host_path, mode=mode, description=description)


@_tool(title="Stop sharing a Mac folder", annotations=_CHANGE)
async def vm_unshare_folder(ctx: Context, name: str, consent: ManageVmConsent, vm: str | None = None) -> SharedFolderResult:
    """Remove a shared folder from the VM."""

    target = await S.gate.target(ctx, vm, "manage", consent=consent)
    async with S.gate.audit(target, "vm_unshare_folder", f"unshare {name}"):
        return await S.sharing.unshare_folder(target.uuid, name)


@_tool(title="Port forwarding", annotations=_CHANGE)
async def vm_port_forward(
    ctx: Context,
    consent: PortForwardConsent,
    action: Literal["list", "add", "remove"] = "list",
    vm: str | None = None,
    host_port: int | None = None,
    vm_port: int | None = None,
    protocol: Literal["tcp", "udp"] = "tcp",
    name: str | None = None,
) -> list[PortForward] | PortForward | str:
    """Reach a server in the VM from the Mac: add forwards Mac port host_port to vm_port in this VM (Shared
    network). list shows current rules; remove deletes one by name."""

    target = await S.gate.target(ctx, vm, "manage" if action != "list" else "screen", consent=consent)
    if action == "list":
        return [rule for rule in await list_port_forwards() if rule.destination == target.uuid]
    if action == "add":
        if host_port is None or vm_port is None:
            raise ValueError("add needs host_port and vm_port")
        async with S.gate.audit(target, "vm_port_forward", f"forward {protocol} {host_port} -> {vm_port}"):
            return await add_port_forward(S.vms, target.uuid, host_port, vm_port, protocol=protocol, name=name)
    if not name:
        raise ValueError("remove needs the rule name (see action=list)")
    # Rules are global to the Shared network: only remove one that forwards to this VM.
    mine = [r for r in await list_port_forwards() if r.name == name and r.protocol == protocol and r.destination == target.uuid]
    if not mine:
        raise ValueError(f"{target.name} has no {protocol} port forward named {name!r} (see action=list).")
    async with S.gate.audit(target, "vm_port_forward", f"remove forward {name}"):
        return await remove_port_forward(name, protocol=protocol)


@_tool(title="Install Parallels Tools", annotations=_CHANGE, structured_output=False)
async def vm_install_tools(
    ctx: Context,
    vm: str | None = None,
    force: Annotated[bool, Field(description="Install again even when Parallels Tools is already up to date.")] = False,
) -> CallToolResult:
    """Install or update Parallels Tools (needed for commands, files, clipboard and sign-in checks). Tries a silent
    install; if the guest has no Tools yet, it mounts the installer disc and tells you how to run it via the GUI.
    When the guest already has the same Tools version as this Mac, the call returns without installing unless
    force=true. The install itself is limited to 50s."""

    from .prl import run_argv, run_prlctl

    target = await S.gate.target(ctx, vm, "input")
    async with S.gate.audit(target, "vm_install_tools", "install Parallels Tools"), heartbeat(ctx, "Installing Parallels Tools"):
        status = await S.vms.status(target.uuid)
        if (status.guest_tools_state or "").lower() == "installing" or S.guest.tools_install_pending(target.uuid):
            ahead = isolation_before_tools_hint(getattr(status, "home_path", None))
            raise RuntimeError(ahead or TOOLS_INSTALLING_MESSAGE)
        if not force and (status.guest_tools_state or "").lower() == "installed":
            host = await run_argv("prlctl", "--version", timeout=10)
            if host.ok and _tools_current(status.guest_tools_version, host.stdout):
                return _text(
                    f"Parallels Tools {status.guest_tools_version} is already up to date. Pass force=true to install it again."
                )
        # prlctl keeps reporting installed during a reinstall. Remember the attempt, and
        # the boot it started on, so a success on the old Tools does not clear the flag.
        boot_uptime, boot_id = await _install_boot_sample(target.uuid)
        S.guest.note_tools_install(target.uuid, boot_uptime=boot_uptime, boot_id=boot_id)
        result = await run_prlctl("installtools", target.uuid, timeout=FOREGROUND_LIMIT_S)
        if not result.ok:
            S.guest.clear_tools_install(target.uuid)
        effective = False
        if result.ok:
            await asyncio.sleep(1.0)
            status_after = await S.vms.status(target.uuid)
            tools_state = (status_after.guest_tools_state or "").lower()
            # Only a Parallels Tools disc that installtools attached counts. A disc that was
            # already there, or any other image with "tools" in its name, proves nothing.
            had_tools_disc = _tools_disc_images(status)
            has_tools_disc = bool(_tools_disc_images(status_after) - had_tools_disc)
            if tools_state in {"installing", "installed"} or has_tools_disc:
                effective = True
            else:
                S.guest.clear_tools_install(target.uuid)
        if effective:
            return _text(
                "Parallels Tools installation started. This call waits at most 50s. "
                "Wait for vm_wait_ready before running commands. vm_status can keep saying installed during a reinstall."
            )
        family = await S.vms.os_family(target.uuid)
        is_arm = os.uname().machine == "arm64"
        if getattr(status, "architecture", None):
            is_arm = str(status.architecture).lower() in {"arm", "arm64", "aarch64"}
        iso = tools_iso_path(family, arm=is_arm)
        if iso is None:
            err_msg = result.stderr.strip() if not result.ok else "installtools had no effect and no Tools disc was found"
            raise RuntimeError(f"Silent install failed ({err_msg}) and no Tools disc was found for {family}.")
        from .discs import eject_guest
        await eject_guest(S.guest, target.uuid, family=family)
        attach = await run_prlctl("set", target.uuid, "--device-set", "cdrom0", "--image", str(iso), "--connect", timeout=60.0)
        if not attach.ok:
            raise RuntimeError(f"Could not attach the Parallels Tools disc: {attach.stderr.strip()}")

        guest_exec_works = False
        try:
            probe = await S.guest.execute(target.uuid, ["echo", "ready"], timeout=3.0, retries=0)
            guest_exec_works = bool(probe.ok)
        except Exception:
            guest_exec_works = False

        if guest_exec_works and family in {"linux", "macos"}:
            from . import secrets
            from .secret_ops import run_sudo
            stored = await secrets.get_password(target.uuid)
            if stored is not None:
                # The installer builds kernel modules and takes minutes, so it runs detached as
                # root and logs to /var/log/vmbridge-tools-install.log. Poll vm_wait_ready.
                sudo_script = (
                    "M=$(mktemp -d /tmp/vmb-tools.XXXXXX); "
                    "for d in /dev/sr[0-9]*; do mount -o ro \"$d\" \"$M\" 2>/dev/null || continue; "
                    "[ -x \"$M/install\" ] && break; umount \"$M\" 2>/dev/null; done; "
                    "[ -x \"$M/install\" ] || { echo 'No Parallels Tools disc is mounted.'; exit 3; }; "
                    "setsid nohup sh -c \"'$M/install' --install-unattended-with-deps; umount '$M'\" "
                    "</dev/null >/var/log/vmbridge-tools-install.log 2>&1 & echo started"
                )
                try:
                    sudo_res = await run_sudo(S.guest, target.uuid, sudo_script, timeout=50.0)
                    if sudo_res.get("ok"):
                        return _text(
                            f"Attached {iso.name} and started the Parallels Tools installer as root with the stored password "
                            "(log: /var/log/vmbridge-tools-install.log in the guest). It takes a few minutes; then vm_restart and vm_wait_ready."
                        )
                except Exception:
                    pass

        steps = {
            "linux": "Mounted the Parallels Tools disc in the VM's CD drive. Open a terminal (vm_key 'ctrl+alt+t'), then type: "
            "sudo /media/$USER/*/install --install-unattended-with-deps (or use vm_type_secret to type the sudo password), "
            "wait for 'installed successfully', then vm_restart.",
            "windows": "Mounted the Parallels Tools disc in the VM's CD drive. Open File Explorer to the DVD drive and run 'PTAgent.exe' "
            "(or accept the AutoPlay prompt), approve the UAC prompt, finish the installer, then restart.",
            "macos": "Mounted the Parallels Tools disc in Finder. Open 'Parallels Tools', run 'Install', approve "
            "system extension prompts, then restart.",
        }
        return _text(
            f"Silent install had no effect ({result.stderr.strip() or 'no Tools in the guest'}). Mounted {iso.name} in the VM's CD drive.\n"
            + steps.get(family, "Run the installer from the mounted disc.")
        )


_TOOLS_ISO = re.compile(r"^prl-tools(?:-[a-z0-9]+)*\.iso$", re.IGNORECASE)


def _tools_disc_images(status: Any) -> set[str]:
    """Connected optical images that are a Parallels Tools installer ISO (prl-tools-lin.iso, prl-tools-win-arm.iso...)."""

    found: set[str] = set()
    for device, info in (getattr(status, "optical_discs", None) or {}).items():
        if not isinstance(info, dict):
            continue
        image = str(info.get("image", "") or "")
        name = image.replace("\\", "/").rsplit("/", 1)[-1]
        if not _TOOLS_ISO.match(name):
            continue
        if str(info.get("state", "connected")).lower() in {"disconnected", "disabled"} or info.get("enabled") is False:
            continue
        found.add(f"{device}:{image}")
    return found


@_tool(title="Optimize Windows for automation", annotations=_CHANGE)
async def vm_optimize_windows(ctx: Context, vm: str | None = None, exclusion_paths: list[str] | None = None, exclusion_processes: list[str] | None = None) -> WindowsOptimizationResult:
    """Windows guests: add Defender exclusions (avoids EPERM/EBUSY file locks in builds) and set the PowerShell
    execution policy to Bypass."""

    target = await S.gate.target(ctx, vm, "admin")
    async with S.gate.audit(target, "vm_optimize_windows", "optimize Windows"):
        return await S.manage.optimize_windows(target.uuid, exclusion_paths=exclusion_paths, exclusion_processes=exclusion_processes)


@_tool(title="Installable systems", annotations=_READ)
async def vm_systems(ctx: Context, check_latest: bool = False) -> list[dict[str, Any]]:
    """Systems vm_create can download and install (Ubuntu, Fedora, Debian, Kali, macOS). check_latest=true resolves
    the current version and download size from each vendor."""

    from .systems import list_systems

    S.gate.scope(ctx)
    return await list_systems(resolve=check_latest)


@_tool(title="Create a VM", annotations=_CHANGE, meta=_CORE)
async def vm_create(
    ctx: Context,
    name: str,
    consent: ManageConsent,
    system: str | None = None,
    image_path: str | None = None,
    user: str = "agent",
    generate_password: bool = False,
    cpus: int | None = None,
    memory_mb: int | None = None,
    disk_gb: int | None = None,
    start: bool = True,
    headless: bool = False,
) -> dict[str, Any]:
    """Use when the task needs a fresh, isolated machine and no suitable VM exists. Create a new VM from a catalog system (see vm_systems: downloads the image, checking the vendor's published
    SHA-256 where there is one; Apple publishes none for macOS restore images) or from an ISO / macOS .ipsw on the
    Mac (image_path), then boot its installer. Needs 'manage all VMs'. Downloads can take a while; progress is
    reported. For Ubuntu, generate_password=true installs unattended and saves the password; then call
    vm_finish_install every couple of minutes until it reports finished=true."""

    from .policy import AgentControlError as _ACE
    from .systems import create_vm

    scope = S.gate.scope(ctx)
    if scope.kind == "inside":
        raise _ACE("Agents inside a VM cannot create VMs.")
    try:
        S.policy.check(scope, NEW_VM, "manage")
    except _ACE:
        if not S.gate.apply_consent(scope, "manage", consent):
            raise

    async def progress(done: float, total: float | None, message: str) -> None:
        try:
            await ctx.report_progress(done, total, message)
        except Exception:
            pass

    started = __import__("time").monotonic()
    try:
        result = await create_vm(
            S.vms, name, system=system, image_path=image_path, user=user, generate_password=generate_password,
            cpus=cpus, memory_mb=memory_mb, disk_gb=disk_gb,
            start=start, headless=headless, progress=progress,
        )
    except Exception as exc:
        S.log.record(source=scope.label, client=scope.client, action="vm_create", summary=f"create {name!r}", ok=False, error=str(exc))
        raise
    S.log.record(
        source=scope.label, client=scope.client, action="vm_create", summary=f"created {name!r} from {system or image_path}",
        ok=True, vm_uuid=result.uuid, vm_name=result.name, duration_ms=int((__import__("time").monotonic() - started) * 1000),
    )
    return result.model_dump()


@_tool(title="Finish Unattended Install", annotations=_CHANGE, meta=_CORE)
async def vm_finish_install(
    ctx: Context,
    consent: ManageVmConsent = None,
    vm: str | None = None,
) -> dict[str, Any]:
    """Verify an unattended Ubuntu installation has completed, eject and detach the installer
    and seed discs, and delete the host seed file. Call this after the VM has finished installing
    and rebooted."""
    from .autoinstall import finish

    target = await S.gate.target(ctx, vm, "manage", consent=consent)
    async with S.gate.audit(target, "vm_finish_install", "finish unattended install"):
        return await finish(S.guest, S.computer, target.uuid)


@_tool(title="Run in a throwaway clone", annotations=_EXEC, meta=_CORE)
async def vm_run_ephemeral(
    ctx: Context,
    command: str,
    consent: ManageVmConsent,
    vm: str | None = None,
    copy_in: list[dict[str, str]] | None = None,
    copy_out: list[dict[str, str]] | None = None,
    admin: bool = False,
    timeout_s: float = 1800.0,
    keep: bool = False,
) -> dict[str, Any]:
    """Use for untrusted code or a clean-room test that must not change any VM. CI-style run: linked-clone a shut-down VM, boot it headless, copy files in ([{"host": <path>, "guest": <path>}]), run
    the shell command, copy results out ([{"guest": <path>, "host": <path>}]) and delete the clone. The base VM is untouched.
    Needs 'manage all VMs'."""

    from .ci import run_ephemeral

    target = await S.gate.target(ctx, vm, "manage", consent=consent)
    await _refuse_while_stopping(target.uuid)
    capped, note = foreground_timeout(timeout_s)
    async with S.gate.audit(target, "vm_run_ephemeral", f"ephemeral run: {command[:120]}"), heartbeat(ctx, "Ephemeral run"):
        result = await run_ephemeral(
            S, target.uuid, command, copy_in=copy_in, copy_out=copy_out, admin=admin,
            timeout_s=capped, boot_timeout_s=min(20.0, capped), keep=keep,
        )
    payload = result.model_dump()
    if note:
        payload["log"] = [*payload["log"], note]
    return payload


# ---------------------------------------------------------------------------------
# Diagnostics
# ---------------------------------------------------------------------------------


@_tool(title="Diagnostics", annotations=_READ)
async def vm_doctor(ctx: Context, vm: str | None = None) -> DoctorReport:
    """Check the Mac (Parallels CLI and version, Pro edition, VMs, whether the SDK loads) and optionally a guest
    (OS, runtimes, build tools)."""

    scope = S.gate.scope(ctx)
    if scope.kind == "inside":
        # Host checks would reveal the Mac's setup and other VMs' names.
        from .doctor import check_guest

        target = await S.gate.target(ctx, vm, "exec", read_only=True)
        checks = await check_guest(S.guest, target.uuid)
        return DoctorReport(all_ok=not any(c.status == "FAIL" for c in checks), host_checks=[], guest_checks=checks)
    if vm:
        target = await S.gate.target(ctx, vm, "exec", read_only=True)
        return await run_doctor_report(guest=S.guest, vm=target.uuid)
    return await run_doctor_report()


@_tool(title="Release notes", annotations=_READ)
async def vm_changelog(latest_only: bool = False) -> str:
    """What changed in this server, from CHANGELOG.md."""

    return _changelog(latest_only)


def _changelog(latest_only: bool = False) -> str:
    here = Path(__file__).resolve().parent
    # A checkout (editable install) has it next to the package; a wheel carries a copy inside.
    changelog_path = next((p for p in (here.parent / "CHANGELOG.md", here / "CHANGELOG.md") if p.is_file()), None)
    if changelog_path is None:
        return "# Changelog\n\nNo CHANGELOG.md found."
    content = changelog_path.read_text(encoding="utf-8")
    if not latest_only:
        return content
    parts = content.split("\n## ")
    for part in parts[1:]:
        if not part.startswith("[Unreleased]"):
            return "## " + part.strip()
    return content


@mcp.resource(
    "parallels://changelog",
    name="changelog",
    title="VMBridge changelog",
    description="Release notes for this server.",
    mime_type="text/markdown",
)
def get_changelog() -> str:
    return _changelog()


def _configure_logging() -> None:
    debug_mode = os.getenv("VMBRIDGE_DEBUG", os.getenv("PARALLELS_MCP_DEBUG", "0")).lower() in {"1", "true", "yes", "debug"}
    logging.basicConfig(
        level=logging.DEBUG if debug_mode else logging.WARNING,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        stream=sys.stderr,
    )


def main() -> None:
    """Entry point: `vmbridge` runs the stdio MCP server; subcommands live in cli.py."""

    from .cli import main as cli_main

    cli_main()


def run_stdio() -> None:
    _configure_logging()
    mcp.run()


def _suggest_argument(unknown: str, known: list[str]) -> str | None:
    """The parameter an agent most likely meant, when the names are close."""

    if f"{unknown}_s" in known:
        return f"{unknown}_s"
    if unknown.endswith("_s") and unknown[:-2] in known:
        return unknown[:-2]
    matches = difflib.get_close_matches(unknown, known, n=1, cutoff=0.6)
    return matches[0] if matches else None


def _unknown_argument_message(tool: str, unknown: list[str], known: list[str]) -> str:
    parts: list[str] = []
    suggested = False
    for name in unknown:
        suggestion = _suggest_argument(name, known)
        if suggestion:
            suggested = True
            parts.append(f"{name!r} (did you mean {suggestion!r}?)")
        else:
            parts.append(repr(name))
    noun = "argument" if len(unknown) == 1 else "arguments"
    message = f"Unknown {noun} for {tool}: {', '.join(parts)}."
    if not suggested:
        shown = ", ".join(known[:12])
        if shown:
            message += f" Known arguments: {shown}."
    return message


def _install_strict_arguments(server: MCPServer) -> None:
    """Reject tool arguments the function does not take, and suggest a close name.

    The SDK drops unknown keys. ``timeout`` then silently does nothing when the
    parameter is ``timeout_s``.
    """

    for tool in server._tool_manager.list_tools():
        model = tool.fn_metadata.arg_model
        accepted = set(model.model_fields)
        for field in model.model_fields.values():
            if field.alias:
                accepted.add(field.alias)
        # Resolvers and the context are not agent arguments, but a client may echo them.
        accepted.update(tool.resolved_params)
        if tool.context_kwarg:
            accepted.add(tool.context_kwarg)
        suggestable = sorted(set(model.model_fields) | {field.alias for field in model.model_fields.values() if field.alias})
        original = tool.fn_metadata.validate_arguments

        def validate(arguments: dict[str, Any], *, _accepted=frozenset(accepted), _known=suggestable, _original=original, _tool=tool.name) -> dict[str, Any]:
            unknown = [key for key in arguments if key not in _accepted]
            if unknown:
                # Raise a schema error. MCP 2.3 treats any other exception from a
                # custom validator as a crash and hides the message; 2.0 wraps it.
                from pydantic import ValidationError

                class _ArgumentError(ValidationError):
                    def __str__(self) -> str:
                        text = getattr(self, "_vmbridge_message", "")
                        return text or ValidationError.__str__(self)

                message = _unknown_argument_message(_tool, unknown, _known)
                error = _ArgumentError.from_exception_data(
                    _tool,
                    [
                        {
                            "type": "value_error",
                            "loc": (unknown[0],),
                            "msg": message,
                            "input": arguments.get(unknown[0]),
                            "ctx": {"error": message},
                        }
                    ],
                )
                error._vmbridge_message = message  # type: ignore[attr-defined]
                raise error
            return _original(arguments)

        object.__setattr__(tool.fn_metadata, "validate_arguments", validate)


_install_strict_arguments(mcp)


if __name__ == "__main__":
    main()
