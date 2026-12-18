"""One-click "Add to Claude Code / Codex / Gemini / Cursor / …", on the Mac or inside a VM.

On the Mac the agent launches this server over stdio. Inside a VM the agent talks
to the daemon over HTTP with that VM's token; its config is written *in the
guest* through Parallels Tools, as the signed-in user, so nothing has to be typed
inside the VM.
"""

from __future__ import annotations

import asyncio
import json
import shlex
from typing import Any

from . import connect
from .connect import DEFAULT_SERVER_NAME, HttpServer, StdioServer
from .credentials import note_secret, redact
from .files import MAX_READ_BYTES


def host_server() -> StdioServer:
    from .daemon import cli_command

    command = cli_command()
    return StdioServer(command=command[0], args=list(command[1:]), env={})


def list_host_agents() -> list[dict[str, Any]]:
    rows = []
    # home=None: the real home, with the agents' own location overrides (CODEX_HOME, ...).
    for row in connect.detect_agents(None):
        spec = connect.AGENTS.get(row.get("id", ""))
        rows.append({**row, "supports_inside": bool(spec and spec.supports_http)})
    return rows


async def connect_host(agent: str, *, remove: bool = False) -> dict[str, Any]:
    if agent not in connect.AGENTS:
        return {"ok": False, "message": f"Unknown agent {agent!r}. Known: {', '.join(sorted(connect.AGENTS))}"}
    # The *_host planners read the real file where the agent keeps it, honouring its own
    # location overrides (CLAUDE_CONFIG_DIR, CODEX_HOME, ...), and look for its CLI.
    if remove:
        plan = connect.plan_disconnect_host(agent, DEFAULT_SERVER_NAME)
    else:
        plan = connect.plan_connect_host(agent, DEFAULT_SERVER_NAME, host_server())
    try:
        detail = await connect.apply_plan(plan)
    except Exception as exc:
        return {"ok": False, "message": f"{plan.summary} failed: {exc}"}
    note = connect.AGENTS[agent].notes
    if remove and note:
        note = note.replace("after adding", "after removing")
    warnings = "".join(f" Note: {w}" for w in plan.warnings)
    return {"ok": True, "message": plan.summary + (f" {note}" if note else "") + warnings, "detail": detail}


def inside_snippets(url: str | None, token: str | None) -> dict[str, str]:
    """Copy-paste setup for agents installed inside a VM."""

    if not url or not token:
        return {}
    header = f"Authorization: Bearer {token}"
    server = HttpServer(url=url, headers={"Authorization": f"Bearer {token}"})
    snippets = {
        "claude-code": f"claude mcp add --transport http --scope user {DEFAULT_SERVER_NAME} {url} --header '{header}'",
        "json": json.dumps({"mcpServers": {DEFAULT_SERVER_NAME: {"type": "http", "url": url, "headers": {"Authorization": f"Bearer {token}"}}}}, indent=2),
    }
    for agent in ("codex", "gemini", "cursor", "vscode"):
        try:
            snippets[agent] = connect.merge_config(agent, None, DEFAULT_SERVER_NAME, server)
        except Exception:
            continue
    return snippets


async def _guest_home(uuid: str, family: str) -> str:
    from .services import get_services

    services = get_services()
    if family == "windows":
        script = (
            "$u = (Get-CimInstance Win32_ComputerSystem).UserName; if (-not $u) { exit 3 }; "
            "$sid = (New-Object System.Security.Principal.NTAccount($u)).Translate([System.Security.Principal.SecurityIdentifier]).Value; "
            "(Get-ItemProperty \"HKLM:\\SOFTWARE\\Microsoft\\Windows NT\\CurrentVersion\\ProfileList\\$sid\").ProfileImagePath"
        )
        result = await services.guest.run_shell(uuid, script, admin=True)
        if not result.ok or not result.stdout.strip():
            raise RuntimeError("Nobody is signed in to the Windows guest; sign in first (vm_sign_in).")
        return result.stdout.strip().splitlines()[-1]
    session = await services.guest.session(uuid)
    if session is None:
        raise RuntimeError("No user account found in the guest.")
    return session.home


# A guest agent config bigger than this is not something we should rewrite blind.
MAX_GUEST_CONFIG_BYTES = 16 * 1024 * 1024


async def _guest_config(services: Any, uuid: str, agent: str, family: str, home: str) -> tuple[str | None, str | None]:
    """The guest file to edit, and its current text.

    The first candidate that already exists wins, so OpenCode's ``opencode.jsonc`` and Cline's legacy
    VS Code file are updated in place.  Otherwise the primary location, which may not exist yet.
    """

    candidates = connect.config_path_candidates(agent, family, home)
    for candidate in candidates:
        text = await _read_guest_config(services, uuid, candidate)
        if text is not None:
            return candidate, text
    if not candidates:
        return None, None
    return candidates[0], None


async def _read_guest_config(services: Any, uuid: str, path: str) -> str | None:
    """The agent's config text in the guest; None only when the file does not exist.

    Any other failure (unreadable, not UTF-8 text, too big) raises: writing a fresh
    file over a config we could not read would erase the user's other settings.
    """

    from .files import GuestFileError

    parts: list[str] = []
    offset = 0
    while True:
        try:
            read = await services.files.read(uuid, path, offset=offset, max_bytes=MAX_READ_BYTES)
        except GuestFileError as exc:
            if offset == 0 and str(exc).strip().startswith("No such file"):
                return None
            raise RuntimeError(f"Could not read {path} in the guest ({exc}); it was left unchanged.") from exc
        if read.encoding != "utf-8":
            raise RuntimeError(f"{path} in the guest is not UTF-8 text; it was left unchanged. Re-save it as UTF-8.")
        parts.append(read.content)
        offset += read.bytes_read
        if read.eof or read.bytes_read <= 0:
            return "".join(parts)
        if offset > MAX_GUEST_CONFIG_BYTES:
            raise RuntimeError(f"{path} in the guest is larger than {MAX_GUEST_CONFIG_BYTES // (1024 * 1024)} MB; it was left unchanged.")


async def connect_inside(agent: str, vm: str, *, remove: bool = False) -> dict[str, Any]:
    """Write `agent`'s MCP config inside the guest so it reaches this VM through the daemon."""

    from .daemon import inside_urls
    from .services import get_services

    services = get_services()
    if agent not in connect.AGENTS:
        return {"ok": False, "message": f"Unknown agent {agent!r}"}
    spec = connect.AGENTS[agent]
    if not spec.supports_http:
        return {"ok": False, "message": f"{spec.name} cannot use a remote (HTTP) MCP server, so it cannot be set up inside a VM."}
    uuid = await services.vms.resolve(vm)
    entry = services.policy.load().vm(uuid)
    if not entry.inside_agent or not entry.token:
        return {"ok": False, "message": "Turn on 'Agent inside the VM' for this VM first."}
    note_secret(entry.token)
    try:
        addresses = (await services.vms.status(uuid)).ip_addresses
    except Exception:
        addresses = []
    urls = await asyncio.to_thread(inside_urls, None, addresses)  # runs prlsrvctl: keep it off the event loop
    if not urls:
        return {"ok": False, "message": "The Mac has no Parallels Shared network address, so a VM cannot reach the daemon."}
    family = await services.vms.os_family(uuid)
    if family not in {"linux", "macos", "windows"}:
        return {"ok": False, "message": f"Unsupported guest OS family {family!r}"}
    home = await _guest_home(uuid, family)
    server = HttpServer(url=urls[0], headers={"Authorization": f"Bearer {entry.token}"})
    path, existing = await _guest_config(services, uuid, agent, family, home)
    binary = spec.cli
    cli_ok = False
    # Windows guest commands run as SYSTEM: an agent CLI run that way would register the
    # server in SYSTEM's profile, not the user's, so Windows always edits the file instead.
    if binary and family != "windows":
        probe = await services.guest.run_shell(uuid, f"command -v {binary} >/dev/null 2>&1 && echo yes")
        cli_ok = probe.ok and "yes" in probe.stdout

    def make_plan(text: str | None, use_cli: bool):
        if remove:
            return connect.plan_disconnect(
                agent, DEFAULT_SERVER_NAME, os_family=family, home=home, existing_text=text,
                prefer_cli=use_cli, cli_available=use_cli, path=path,
            )
        return connect.plan_connect(
            agent, DEFAULT_SERVER_NAME, server, os_family=family, home=home, existing_text=text,
            prefer_cli=use_cli, cli_available=use_cli, path=path,
        )

    plan = make_plan(existing, cli_ok)
    log: list[str] = []
    note = f" {spec.notes}" if spec.notes else ""
    if remove and note:
        note = note.replace("after adding", "after removing")

    async def lock_down(target_path: str) -> None:
        # The file holds this VM's bearer token: keep it to the guest user.
        if family != "windows":
            await services.guest.execute(uuid, ["chmod", "600", target_path])

    def finish() -> dict[str, Any]:
        warnings = "".join(f" Note: {w}" for w in plan.warnings)
        return {"ok": True, "message": plan.summary + " inside the VM." + note + warnings, "log": "\n".join(log)}

    if plan.commands:
        failure = None
        for command in plan.commands:
            # A login shell, so CLIs installed per-user (e.g. ~/.local/bin/claude) are on PATH.
            result = await services.guest.run_shell(uuid, shlex.join(command.argv), timeout=120)
            log.append(f"$ {command.redacted()} -> exit {result.returncode}")
            if not result.ok:
                failure = redact(
                    f"{' '.join(command.argv[:3])} failed in the guest: {(result.stderr or result.stdout).strip()[:500]}"
                )
                break
        if failure is None:
            # The agent's own CLI did it; the file edit is only the fallback.
            if path and not remove:
                await lock_down(path)
            return finish()
        if not path:
            return {"ok": False, "message": failure, "log": "\n".join(log)}
        # Fall back to editing the file, merged against what is there now (the CLI may have got partway).
        plan = make_plan(await _read_guest_config(services, uuid, path), False)
        log.append(f"falling back to editing {path}")
    for edit in plan.edits:
        await services.files.write(uuid, edit.path, edit.content)
        await lock_down(edit.path)
        log.append(f"wrote {edit.path}")
    return finish()
