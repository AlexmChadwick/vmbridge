"""Command-line interface.

``vmbridge`` with no arguments runs the MCP server over stdio (what agents
launch). ``parallels-pro-mcp`` and ``guest-vm-agents`` are the same command.
Subcommands manage permissions, passwords, the daemon and agent connections,
and ``tool`` calls any MCP tool by name, the same surface agents use.
Every command takes ``--json``.
"""

from __future__ import annotations

import argparse
import asyncio
import getpass
import json
import os
import shlex
import sys
from pathlib import Path
from typing import Any

from . import version_label
from .brand import CLI_ALIASES, CLI_COMMAND, PRODUCT_NAME, TAGLINE, first_env
from .launch import isolate_bundled_interpreter


def _print(data: Any, as_json: bool) -> None:
    if as_json:
        print(json.dumps(data, indent=2, default=str))
    elif isinstance(data, str):
        print(data)
    else:
        print(json.dumps(data, indent=2, default=str))


def _local_time(ts: str) -> str:
    from datetime import datetime

    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone().strftime("%Y-%m-%d %H:%M:%S")
    except ValueError:
        return ts[:19].replace("T", " ")


def _onoff(value: str | None) -> bool | None:
    if value is None:
        return None
    lowered = value.lower()
    if lowered in {"on", "true", "yes", "1", "enable", "enabled"}:
        return True
    if lowered in {"off", "false", "no", "0", "disable", "disabled"}:
        return False
    raise argparse.ArgumentTypeError(f"expected on/off, got {value!r}")


async def _resolve_record(vm: str) -> tuple[str, str]:
    from .cleanup import orphan_uuid
    from .vm import VmNotFoundError

    # UUID access to local records does not depend on Parallels availability.
    try:
        uuid = orphan_uuid(vm)
    except ValueError:
        return await _resolve(vm)
    return uuid, uuid


async def _resolve(vm: str) -> tuple[str, str]:
    from .services import get_services

    services = get_services()
    uuid = await services.vms.resolve(vm)
    name = next((v.name for v in await services.vms.list_vms() if v.uuid == uuid), vm)
    return uuid, name


# -- status --------------------------------------------------------------------------


async def status_data(*, close_native: bool = True) -> dict[str, Any]:
    """The shared status document (CLI `status --json` and the daemon's /api/status).

    The daemon passes close_native=False: its SDK worker is shared with agents,
    and closing it on every app poll would kill their in-flight input.
    """

    from . import secrets
    from .audit import ActivityLog
    from .policy import PolicyStore, policy_json
    from .services import get_services

    services = get_services()
    policy = PolicyStore().load()
    vms: list[dict[str, Any]] = []
    last: dict[str, dict[str, Any]] = {}
    for event in ActivityLog().read(limit=500):
        if event.get("vm"):
            last[event["vm"]] = event
    for vm in await services.vms.inventory():
        agent = services.policy.describe(vm.uuid)
        try:
            agent["has_password"] = await secrets.has_password(vm.uuid)
        except Exception:
            agent["has_password"] = False
        vms.append(
            {
                "uuid": vm.uuid,
                "name": vm.name,
                "state": vm.status,
                "os": vm.os,
                "os_family": vm.os_family,
                "ip": vm.ip_address,
                "tools": vm.guest_tools_state or "unknown",
                "vm_type": vm.vm_type,
                "agent": agent,
                "last_activity": last.get(vm.uuid),
            }
        )
    sdk_error = None
    try:
        await services.native.call("ping", timeout=15)
        sdk = True
    except Exception as exc:
        sdk, sdk_error = False, str(exc)
    finally:
        if close_native:
            await services.native.close()
    parallels: dict[str, Any] = {"sdk": sdk, "sdk_error": sdk_error}
    try:
        from .prl import run_argv

        info = await run_argv("prlsrvctl", "info", "-j", timeout=15)
        data = json.loads(info.stdout or "{}")
        parallels["version"] = data.get("Version")
        if edition := data.get("Edition"):
            parallels["edition"] = edition
    except Exception as exc:
        parallels["error"] = str(exc)
    policy_data = policy_json(policy)
    policy_data.pop("vms", None)

    return {
        "version": version_label(),
        "parallels": parallels,
        "policy": policy_data,
        "vms": vms,
    }


# -- commands ------------------------------------------------------------------------


async def cmd_status(args: argparse.Namespace) -> int:
    data = await status_data()
    if args.json:
        _print(data, True)
        return 0
    p = data["parallels"]
    print(f"{PRODUCT_NAME} {data['version']} {TAGLINE} | Parallels {p.get('version', '?')}, SDK {'ok' if p['sdk'] else 'unavailable: ' + str(p['sdk_error'])}")
    pol = data["policy"]
    print(f"Manage all VMs: {'on' if pol['manage_all_vms'] else 'off'}   Agents paused: {'YES' if pol['agents_paused'] else 'no'}")
    print()
    for vm in data["vms"]:
        a = vm["agent"]
        flags = [
            "control" if a["agent_control"] else "no-control",
            "PAUSED" if a["paused"] else "",
            "inside-agent" if a["inside_agent"] else "",
            "password" if a.get("has_password") else "",
        ]
        print(f"  {vm['name']:<28} {vm['state']:<10} {vm['os_family']:<8} tools={vm['tools']:<14} {' '.join(f for f in flags if f)}")
    return 0


async def cmd_agent(args: argparse.Namespace) -> int:
    from .audit import ActivityLog
    from .policy import PolicyStore, policy_json

    store = PolicyStore()
    log = ActivityLog()
    action = args.agent_action
    if action == "manage-all":
        value = _onoff(args.value)
        store.update(lambda p: setattr(p, "manage_all_vms", bool(value)))
        log.record(source="user", action="policy", summary=f"Manage all VMs {'on' if value else 'off'}", ok=True)
        _print({"manage_all_vms": value}, args.json)
        return 0
    if action in {"pause", "resume"}:
        paused = action == "pause"
        if args.all or not args.vm:
            store.update(lambda p: setattr(p, "agents_paused", paused))
            log.record(source="user", action="policy", summary=("Paused" if paused else "Resumed") + " all agents", ok=True)
            _print({"agents_paused": paused}, args.json)
            return 0
        uuid, name = await _resolve(args.vm)
        store.update_vm(uuid, name=name, paused=paused)
        log.record(source="user", action="policy", summary=("Paused" if paused else "Resumed") + f" agents on {name}", ok=True, vm_uuid=uuid, vm_name=name)
        _print({"vm": name, "paused": paused}, args.json)
        return 0
    if action == "list":
        _print(policy_json(store.load()), True)
        return 0
    if action == "set":
        uuid, name = await _resolve(args.vm)
        changes = {
            key: value
            for key, value in {
                "agent_control": _onoff(args.control),
                "admin_exec": _onoff(args.admin),
                "inside_agent": _onoff(args.inside_agent),
                "inside_self_manage": _onoff(args.inside_self_manage),
                "auto_checkpoint": _onoff(args.auto_checkpoint),
                "confirm_destructive": _onoff(args.confirm_destructive),
                "paused": _onoff(args.paused),
            }.items()
            if value is not None
        }
        if not changes:
            print(f"Nothing to change. See: {CLI_COMMAND} agent set --help", file=sys.stderr)
            return 2
        entry = store.update_vm(uuid, name=name, **changes)
        log.record(source="user", action="policy", summary=f"{name}: " + ", ".join(f"{k}={'on' if v else 'off'}" for k, v in changes.items()), ok=True, vm_uuid=uuid, vm_name=name)
        _print({"vm": name, "uuid": uuid, **store.describe(uuid), "token": "set" if entry.token else None}, args.json)
        return 0
    if action == "token":
        uuid, name = await _resolve(args.vm)
        if args.rotate:
            token = store.rotate_token(uuid)
        else:
            entry = store.load().vm(uuid)
            if not entry.inside_agent or not entry.token:
                print(f"'Agent inside the VM' is off for {name}. Turn it on with: {CLI_COMMAND} agent set {name!r} --inside-agent on", file=sys.stderr)
                return 2
            token = entry.token
        from .daemon import inside_urls
        from .services import get_services

        try:
            addresses = (await get_services().vms.status(uuid)).ip_addresses
        except Exception:
            addresses = []
        _print({"vm": name, "token": token, "urls": inside_urls(None, addresses), "header": f"Authorization: Bearer {token}"}, args.json)
        return 0
    raise SystemExit(f"unknown agent action {action}")


async def cmd_password(args: argparse.Namespace) -> int:
    from . import secrets
    from .audit import ActivityLog
    from .policy import PolicyStore

    uuid, name = await (_resolve(args.vm) if args.password_action == "set" else _resolve_record(args.vm))
    if args.password_action == "set":
        user = args.user or input(f"Guest user name for {name}: ").strip()
        password = sys.stdin.readline().rstrip("\n") if args.stdin else getpass.getpass(f"Password for {user} in {name}: ")
        await secrets.set_password(uuid, user, password)
        PolicyStore().update_vm(uuid, name=name, signin_user=user)
        ActivityLog().record(source="user", action="password", summary=f"Stored sign-in password for {user} on {name}", ok=True, vm_uuid=uuid, vm_name=name)
        _print({"vm": name, "user": user, "has_password": True}, args.json)
    elif args.password_action == "clear":
        deleted = await secrets.delete_password(uuid)
        store = PolicyStore()
        if uuid in store.load().vms:
            store.update_vm(uuid, signin_user=None)
        _print({"vm": name, "deleted": deleted, "has_password": False}, args.json)
    else:
        stored = await secrets.get_password(uuid)
        _print({"vm": name, "has_password": stored is not None, "user": stored[0] if stored else None}, args.json)
    return 0


async def cmd_log(args: argparse.Namespace) -> int:
    from .audit import ActivityLog

    log = ActivityLog()
    events = log.read(limit=args.limit, vm=args.vm)
    if args.json and not args.follow:
        _print(events, True)
        return 0

    def show(event: dict[str, Any]) -> None:
        mark = "✓" if event.get("ok") else "✗"
        who = event.get("client") or event.get("source")
        line = f"{_local_time(event['ts'])}  {mark} {(event.get('vm_name') or '-')[:20]:<20} {who or '':<14} {event.get('action', ''):<18} {event.get('summary', '')}"
        if event.get("error"):
            line += f"  — {event['error'][:200]}"
        print(json.dumps(event) if args.json else line, flush=True)

    for event in events:
        show(event)
    if args.follow:
        seen = events[-1]["ts"] if events else ""
        try:
            while True:
                await asyncio.sleep(1.0)
                for event in log.read(limit=200, vm=args.vm):
                    if event["ts"] > seen:
                        show(event)
                        seen = event["ts"]
        except KeyboardInterrupt:
            return 0
    return 0


async def cmd_tool(args: argparse.Namespace) -> int:
    """Call an MCP tool in-process, like an agent on the Mac would."""

    from mcp_types import ImageContent, TextContent

    from .server import mcp

    arguments = json.loads(args.arguments) if args.arguments else {}
    if args.name == "list":
        tools = await mcp.list_tools()
        _print([{"name": t.name, "title": t.title, "description": (t.description or "").split("\n")[0]} for t in tools], True)
        return 0
    from mcp.server.mcpserver.exceptions import ToolError

    try:
        result = await mcp.call_tool(args.name, arguments)
    except ToolError as exc:
        print(f"error: {str(exc).removeprefix(f'Error executing tool {args.name}: ')}", file=sys.stderr)
        return 1
    finally:
        try:
            from .services import get_services

            await get_services().native.close()
        except Exception:
            pass
    blocks = getattr(result, "content", result)
    out: list[Any] = []
    for block in blocks if isinstance(blocks, list) else [blocks]:
        if isinstance(block, TextContent):
            out.append(block.text)
        elif isinstance(block, ImageContent):
            if args.save_images:
                import base64

                path = Path(args.save_images).expanduser()
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(base64.b64decode(block.data))
                out.append(f"[image saved to {path}]")
            else:
                out.append(f"[image {block.mime_type}, {len(block.data) * 3 // 4} bytes; pass --save-images PATH]")
        else:
            out.append(block)
    structured = getattr(result, "structured_content", None)
    if structured is not None:
        if isinstance(structured, dict) and set(structured) == {"result"}:
            structured = structured["result"]
        _print(structured, True)
        for item in out:
            if isinstance(item, str) and item.startswith("[image"):
                print(item)
    else:
        for item in out:
            _print(item, False)
    return 1 if getattr(result, "is_error", False) else 0


async def cmd_screenshot(args: argparse.Namespace) -> int:
    from .services import get_services

    services = get_services()
    uuid, name = await _resolve(args.vm)
    try:
        shot = await services.computer.screenshot(uuid, max_size=(args.max_width, args.max_height), image_format=args.format)
    finally:
        await services.native.close()
    if args.out == "-":
        sys.stdout.buffer.write(shot.data)
        return 0
    out = Path(args.out or f"{name}.{'jpg' if shot.mime_type == 'image/jpeg' else 'png'}").expanduser()
    out.write_bytes(shot.data)
    _print({"saved_to": str(out.resolve()), **shot.geometry.describe()}, args.json)
    return 0


async def cmd_run(args: argparse.Namespace) -> int:
    from .services import get_services

    services = get_services()
    uuid, _ = await _resolve(args.vm)
    words = list(args.cmd)
    # Options may also follow the VM name when the command is separated by "--".
    if "--" in words:
        head, words = words[: words.index("--")], words[words.index("--") + 1 :]
        index = 0
        try:
            while index < len(head):
                option = head[index]
                if option == "--admin":
                    args.admin = True
                elif option == "--json":
                    args.json = True
                elif option == "--timeout" and index + 1 < len(head):
                    args.timeout = float(head[index + 1])
                    index += 1
                elif option.startswith("--timeout="):
                    args.timeout = float(option.split("=", 1)[1])
                else:
                    raise ValueError(f"unexpected {option!r} before '--'")
                index += 1
        except ValueError as exc:
            print(f"error: {exc}\nusage: {cli_prog()} run VM [--admin] [--timeout S] [--json] -- COMMAND", file=sys.stderr)
            return 2
    # One argument is a shell line as typed; several are an argv to keep intact.
    command = words[0] if len(words) == 1 else shlex.join(words)
    if not command.strip():
        print(f"usage: {cli_prog()} run VM [--admin] -- COMMAND", file=sys.stderr)
        return 2
    result = await services.guest.run_shell(uuid, command, admin=args.admin, timeout=args.timeout)
    if args.json:
        _print(result.model_dump(), True)
    else:
        if result.stdout:
            print(result.stdout)
        if result.stderr:
            print(result.stderr, file=sys.stderr)
    return result.returncode


async def cmd_doctor(args: argparse.Namespace) -> int:
    from .doctor import run_doctor, run_doctor_report
    from .services import get_services

    if getattr(args, "clean_orphans", False):
        from .cleanup import orphans
        removed = await orphans(get_services().vms, clean=True)
        _print({"cleaned_orphans": removed}, args.json)
        return 0
    if args.json or args.vm:
        report = await run_doctor_report(guest=get_services().guest, vm=args.vm)
        _print(report.model_dump(), args.json)
        return 0 if report.all_ok else 1
    return await run_doctor()


async def cmd_cleanup_orphans(args: argparse.Namespace) -> int:
    from .cleanup import orphans
    from .services import get_services

    removed = await orphans(get_services().vms, clean=True)
    _print({"cleaned_orphans": removed}, args.json)
    if not args.json:
        print(f"Cleaned {len(removed)} orphaned VM record(s).")
    return 0


def cmd_changelog(_: argparse.Namespace) -> int:
    from .server import _changelog

    print(_changelog())
    return 0


async def cmd_daemon(args: argparse.Namespace) -> int:
    from . import daemon

    if args.daemon_action == "run":
        await daemon.serve(port=args.port)
        return 0
    if args.daemon_action == "status":
        _print(daemon.daemon_status(), args.json)
        return 0
    if args.daemon_action == "install":
        _print(daemon.install_launch_agent(), args.json)
        return 0
    if args.daemon_action == "uninstall":
        _print(daemon.uninstall_launch_agent(), args.json)
        return 0
    if args.daemon_action == "stop":
        _print(daemon.stop_daemon(), args.json)
        return 0
    raise SystemExit(f"unknown daemon action {args.daemon_action}")


async def cmd_connect(args: argparse.Namespace) -> int:
    from . import agents

    if args.agent == "list" or args.agent is None:
        _print(agents.list_host_agents(), True)
        return 0
    if args.inside:
        result = await agents.connect_inside(args.agent, args.inside, remove=args.remove)
    else:
        result = await agents.connect_host(args.agent, remove=args.remove)
    _print(result, args.json)
    return 0 if result.get("ok") else 1


# -- parser --------------------------------------------------------------------------


async def cmd_notes(args: argparse.Namespace) -> int:
    from . import notes as notes_store

    uuid, name = await _resolve_record(args.vm)
    if args.notes_action == "clear":
        removed = notes_store.delete_notes(uuid)
        _print({"vm": name, "cleared": removed}, args.json)
        return 0
    if args.notes_action == "delete":
        removed = notes_store.delete_note(uuid, args.note_id)
        _print({"vm": name, "deleted": removed}, args.json)
        return 0
    _print({"vm": name, "notes": notes_store.read_notes(uuid, limit=args.limit)}, args.json)
    return 0


async def cmd_jobs(args: argparse.Namespace) -> int:
    from .services import get_services

    services = get_services()
    uuid = None
    if getattr(args, "vm", None):
        uuid, _name = await _resolve_record(args.vm)
    if args.jobs_action == "prune":
        result = await services.jobs.prune(older_than_hours=args.hours, uuid=uuid, job_ids=args.job_ids or None)
        _print(result, args.json)
        return 0
    page = await services.jobs.summarize(uuid, limit=args.limit, offset=args.offset)
    page["jobs"] = [job.model_dump() for job in page["jobs"]]
    _print(page, args.json)
    return 0


def cli_prog() -> str:
    """``vmbridge``, or the alias the user actually typed."""

    name = Path(sys.argv[0]).name
    stem = name[:-4] if name.lower().endswith(".exe") else name
    if stem in {CLI_COMMAND, *CLI_ALIASES}:
        return stem
    return CLI_COMMAND


def build_parser() -> argparse.ArgumentParser:
    prog = cli_prog()
    parser = argparse.ArgumentParser(
        prog=prog,
        description=f"Give AI agents a Parallels Desktop VM as their own computer. {PRODUCT_NAME} {TAGLINE}. Without a command, runs the MCP server on stdio.",
    )
    parser.add_argument("--version", "-V", action="version", version=f"{prog} {version_label()}")
    sub = parser.add_subparsers(dest="command")

    def add(name: str, help_text: str, **kw: Any) -> argparse.ArgumentParser:
        p = sub.add_parser(name, help=help_text, description=help_text, **kw)
        p.add_argument("--json", action="store_true", help="machine-readable output")
        return p

    add("serve", "Run the MCP server on stdio (the default).")
    add("status", "Parallels, SDK, permissions and every VM at a glance.")

    p = add("agent", "Agent permissions ('Allow agent control' and friends).")
    asub = p.add_subparsers(dest="agent_action", required=True)
    a = asub.add_parser("set", help="Change one VM's agent settings")
    a.add_argument("vm")
    a.add_argument("--control", metavar="on|off", help="Allow agent control of this VM")
    a.add_argument("--admin", metavar="on|off", help="Allow root/SYSTEM/administrator commands")
    a.add_argument("--inside-agent", metavar="on|off", help="Let an agent inside this VM control it (issues a token)")
    a.add_argument("--inside-self-manage", metavar="on|off", help="Inside agent may snapshot, revert and restart its VM")
    a.add_argument("--auto-checkpoint", metavar="on|off", help="Snapshot before an agent's first change each session, and before a force stop, restart, or revert")
    a.add_argument("--confirm-destructive", metavar="on|off", help="Ask before a force stop or snapshot revert")
    a.add_argument("--paused", metavar="on|off", help="Take back control (pause agents on this VM)")
    a.add_argument("--json", action="store_true")
    a = asub.add_parser("manage-all", help="Let agents on this Mac create/clone/delete/reconfigure VMs")
    a.add_argument("value", metavar="on|off")
    a.add_argument("--json", action="store_true")
    for name in ("pause", "resume"):
        a = asub.add_parser(name, help=f"{name.title()} agents on one VM, or all with --all")
        a.add_argument("vm", nargs="?")
        a.add_argument("--all", action="store_true")
        a.add_argument("--json", action="store_true")
    a = asub.add_parser("list", help="Show the policy file")
    a.add_argument("--json", action="store_true")
    a = asub.add_parser("token", help="Show (or --rotate) the token for the agent inside a VM")
    a.add_argument("vm")
    a.add_argument("--rotate", action="store_true")
    a.add_argument("--json", action="store_true")

    p = add("password", "Guest sign-in password, kept in a private file.")
    psub = p.add_subparsers(dest="password_action", required=True)
    for name in ("set", "clear", "status"):
        a = psub.add_parser(name)
        a.add_argument("vm")
        a.add_argument("--json", action="store_true")
        if name == "set":
            a.add_argument("--user", help="guest account name")
            a.add_argument("--stdin", action="store_true", help="read the password from stdin instead of prompting")

    p = add("log", "Agent activity log.")
    p.add_argument("--vm")
    p.add_argument("--limit", type=int, default=50)
    p.add_argument("--follow", "-f", action="store_true")

    p = add("tool", "Call an MCP tool by name with JSON arguments (or 'tool list').")
    p.add_argument("name")
    p.add_argument("arguments", nargs="?", help='JSON object, e.g. \'{"vm": "Ubuntu"}\'')
    p.add_argument("--save-images", metavar="PATH", help="write returned screenshots to PATH")

    p = add("screenshot", "Save a VM screenshot.")
    p.add_argument("vm")
    p.add_argument("--out", help="output file, or - for stdout")
    p.add_argument("--format", choices=["png", "jpeg"], default="png")
    p.add_argument("--max-width", type=int, default=1280)
    p.add_argument("--max-height", type=int, default=800)

    p = add("run", "Run a shell command in a VM: run [--admin] [--timeout S] VM -- COMMAND (as the signed-in user; --admin for root/SYSTEM).")
    p.add_argument("vm")
    p.add_argument("--admin", action="store_true")
    p.add_argument("--timeout", type=float, default=300.0)
    p.add_argument("cmd", nargs=argparse.REMAINDER, metavar="command")

    p = add("doctor", "Pre-flight checks for the Mac and optionally a VM.")
    p.add_argument("--clean-orphans", action="store_true", help="remove local records for deleted VM UUIDs")
    p.add_argument("--vm")

    add("cleanup-orphans", "Remove local records for deleted VM UUIDs.")

    add("changelog", "Release notes.")

    p = add("daemon", "Background service: MCP over HTTP for agents inside VMs, plus the native app's API.")
    dsub = p.add_subparsers(dest="daemon_action", required=True)
    for name in ("run", "status", "install", "uninstall", "stop"):
        a = dsub.add_parser(name)
        a.add_argument("--json", action="store_true")
        if name == "run":
            a.add_argument("--port", type=int, default=None)

    p = add("notes", "Agent notes kept on the Mac (they survive a snapshot revert).")
    nsub = p.add_subparsers(dest="notes_action", required=True)
    a = nsub.add_parser("show", help="Print notes for one VM")
    a.add_argument("vm")
    a.add_argument("--limit", type=int, default=20)
    a.add_argument("--json", action="store_true")
    a = nsub.add_parser("clear", help="Delete every note for one VM")
    a.add_argument("vm")
    a.add_argument("--json", action="store_true")
    a = nsub.add_parser("delete", help="Delete one note by id or timestamp")
    a.add_argument("vm")
    a.add_argument("note_id")
    a.add_argument("--json", action="store_true")

    p = add("jobs", "Background jobs started with vm_run.")
    jsub = p.add_subparsers(dest="jobs_action", required=True)
    a = jsub.add_parser("list", help="List job records (one guest probe, bounded)")
    a.add_argument("--vm")
    a.add_argument("--limit", type=int, default=50)
    a.add_argument("--offset", type=int, default=0)
    a.add_argument("--json", action="store_true")
    a = jsub.add_parser("prune", help="Delete job records older than --hours, or the ids you pass")
    a.add_argument("--hours", type=float, default=24)
    a.add_argument("--id", action="append", dest="job_ids", help="Remove this job id (repeatable)")
    a.add_argument("--vm")
    a.add_argument("--json", action="store_true")

    p = add("connect", "Add this server to an AI agent (Claude Code, Codex, Gemini CLI, Cursor, VS Code, …).")
    p.add_argument("agent", nargs="?", help="agent id, or 'list'")
    p.add_argument("--inside", metavar="VM", help="configure the agent installed inside this VM instead of on the Mac")
    p.add_argument("--remove", action="store_true")

    return parser


def main(argv: list[str] | None = None) -> None:
    # Before any child starts. The process itself is already isolated when the
    # bundled launcher passed -P; this covers the SDK worker and a re-exec.
    isolate_bundled_interpreter()
    argv = sys.argv[1:] if argv is None else argv
    # Compatibility with the original CLI spellings.
    aliases = {"version": "--version", "-v": "--version", "check": "doctor", "--doctor": "doctor", "--changelog": "changelog"}
    if argv and argv[0] in aliases:
        argv = [aliases[argv[0]], *argv[1:]]
    if not argv or argv[0] == "serve":
        from .server import run_stdio

        run_stdio()
        return
    parser = build_parser()
    if argv[0] == "run" and "--" in argv:
        # Everything after the first "--" is the command, verbatim: argparse would drop that
        # "--" and treat the next one ("git checkout -- file") as the separator instead.
        cut = argv.index("--")
        args = parser.parse_args(argv[:cut])
        args.cmd = [*args.cmd, "--", *argv[cut + 1 :]]
    else:
        args = parser.parse_args(argv)
    handlers = {
        "status": cmd_status,
        "agent": cmd_agent,
        "password": cmd_password,
        "log": cmd_log,
        "tool": cmd_tool,
        "screenshot": cmd_screenshot,
        "run": cmd_run,
        "doctor": cmd_doctor,
        "cleanup-orphans": cmd_cleanup_orphans,
        "daemon": cmd_daemon,
        "connect": cmd_connect,
        "notes": cmd_notes,
        "jobs": cmd_jobs,
    }
    if args.command == "changelog":
        sys.exit(cmd_changelog(args))
    handler = handlers.get(args.command)
    if handler is None:
        parser.print_help()
        sys.exit(2)
    try:
        code = asyncio.run(handler(args))
    except KeyboardInterrupt:
        code = 130
    except Exception as exc:
        if first_env("VMBRIDGE_DEBUG", "PARALLELS_MCP_DEBUG"):
            raise
        print(f"error: {exc}", file=sys.stderr)
        code = 1
    sys.exit(code)
