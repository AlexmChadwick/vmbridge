"""System environment and Parallels Desktop pre-flight verification."""

from __future__ import annotations

import asyncio
import json
import os
import platform
import re
import shutil
import sys
import urllib.parse
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from . import connect
from . import version_label
from .clipboard import CLIPBOARD_INSTALL
from .desktop import NO_DESKTOP_SESSION, WMCTRL_INSTALL
from .guest import GuestService
from .prl import run_argv, run_prlctl, run_prlctl_json

# The three clients a new install is expected to connect. Each check reports
# the config path and a one-line fix. It never writes the file.
_CLIENTS = (
    ("claude-code", "Claude Code"),
    ("codex", "Codex"),
    ("cursor", "Cursor"),
)
_SERVER_NAMES = (connect.DEFAULT_SERVER_NAME, "vmbridge")
_CLI_NAMES = ("vmbridge", "parallels-pro-mcp", "guest-vm-agents")
_URL_KEYS = ("url", "httpUrl", "serverUrl")


class DoctorCheck(BaseModel):
    """Result of a single pre-flight diagnostic check."""

    model_config = ConfigDict(extra="forbid")

    name: str
    status: str  # PASS, WARN, FAIL
    detail: str


class DoctorReport(BaseModel):
    """Aggregate health and readiness report for host and optional guest VM."""

    model_config = ConfigDict(extra="forbid")

    all_ok: bool
    host_checks: list[DoctorCheck]
    guest_checks: list[DoctorCheck] = Field(default_factory=list)


async def check_host() -> list[DoctorCheck]:
    """Execute host-level pre-flight diagnostics."""
    checks: list[DoctorCheck] = []
    checks.append(DoctorCheck(name="VMBridge", status="PASS", detail=version_label()))

    # 1. Host OS Check
    system = platform.system()
    mac_ver = platform.mac_ver()[0] or "unknown"
    if system == "Darwin":
        checks.append(DoctorCheck(name="Host OS", status="PASS", detail=f"macOS {mac_ver} ({platform.machine()})"))
    else:
        checks.append(DoctorCheck(name="Host OS", status="FAIL", detail=f"{system}. Parallels Desktop runs on macOS."))

    # 2. Python Version Check
    py_ver = sys.version_info
    py_str = f"{py_ver.major}.{py_ver.minor}.{py_ver.micro}"
    if py_ver >= (3, 10):
        checks.append(DoctorCheck(name="Python Version", status="PASS", detail=f"{py_str} (>= 3.10 required)"))
    else:
        checks.append(DoctorCheck(name="Python Version", status="FAIL", detail=f"{py_str}. Please use Python >= 3.10."))

    # 3. prlctl CLI Check
    prlctl_path = shutil.which("prlctl") or "/usr/local/bin/prlctl"
    prlctl_found = shutil.which(prlctl_path) is not None
    if prlctl_found:
        try:
            ver_res = await run_argv(prlctl_path, "--version", timeout=10.0)
            ver_text = ver_res.stdout.strip() or "version unknown"
            checks.append(DoctorCheck(name="Parallels CLI", status="PASS", detail=f"Found '{prlctl_path}' ({ver_text})"))
        except Exception as exc:
            checks.append(DoctorCheck(name="Parallels CLI", status="WARN", detail=f"Execution error on '{prlctl_path}': {exc}"))
    else:
        checks.append(DoctorCheck(name="Parallels CLI", status="FAIL", detail="'prlctl' not found. Ensure Parallels Desktop is installed."))

    # 4. VM Discovery Check
    try:
        vms = await run_prlctl_json("list", "-a", "-j", timeout=15.0)
        if isinstance(vms, list):
            count = len(vms)
            vms_desc = ", ".join(f"{v.get('name', 'unnamed')} ({v.get('status', 'unknown')})" for v in vms[:5])
            checks.append(DoctorCheck(name="Virtual Machines", status="PASS", detail=f"{count} VMs found: {vms_desc}"))
        else:
            checks.append(DoctorCheck(name="Virtual Machines", status="WARN", detail="Unexpected VM list format from Parallels."))
    except Exception as exc:
        checks.append(DoctorCheck(name="Virtual Machines", status="FAIL", detail=f"Failed listing VMs: {exc}"))

    # 5. Parallels Virtualization SDK (screen capture, mouse and keyboard)
    checks.append(await _check_sdk())

    # 6. Claude Code, Codex, and Cursor configs. File reads only.
    checks.extend(check_client_configs())

    # 7. Orphaned local records for deleted VMs
    try:
        from .cleanup import orphans
        from .services import get_services
        missing = await orphans(get_services().vms)
        if missing:
            checks.append(DoctorCheck(
                name="Orphaned records",
                status="WARN",
                detail=f"Found {len(missing)} orphaned record(s) for deleted VMs. Clean up with: vmbridge doctor --clean-orphans (or vmbridge cleanup-orphans).",
            ))
        else:
            checks.append(DoctorCheck(
                name="Orphaned records",
                status="PASS",
                detail="None (clean).",
            ))
    except Exception:
        pass

    return checks


async def _check_sdk() -> DoctorCheck:
    """Load the SDK the way the server does: in a throwaway worker process."""

    from .native import NativeClient
    from .native.sdk import find_sdk_library

    fallback = "Screenshots and keys fall back to prlctl; mouse input is unavailable."
    library = find_sdk_library()
    if library is None:
        return DoctorCheck(name="Parallels SDK", status="WARN", detail=f"Not found with Parallels Desktop. {fallback}")
    client = NativeClient(default_timeout=20.0)
    try:
        await client.call("ping")
        return DoctorCheck(name="Parallels SDK", status="PASS", detail=f"Loads from {library}")
    except Exception as exc:
        return DoctorCheck(name="Parallels SDK", status="WARN", detail=f"{library} would not load ({exc}). {fallback}")
    finally:
        await client.close()


def check_client_configs(home: str | None = None, install: str | None = None) -> list[DoctorCheck]:
    """Whether Claude Code, Codex, and Cursor configs parse and run this install.

    ``home`` is the directory those configs live under (tests pass a temporary
    one). ``install`` is this copy's ``vmbridge`` command; when omitted it is
    read from ``install.json`` or PATH. Nothing here writes a config file.
    """

    if install is None:
        install = current_install_command()
    checks: list[DoctorCheck] = []
    for agent_id, label in _CLIENTS:
        try:
            checks.append(_check_client(agent_id, label, home, install))
        except Exception as exc:
            checks.append(
                DoctorCheck(
                    name=label,
                    status="WARN",
                    detail=f"Could not read the config ({_one_line(str(exc))}). {_fix(agent_id)}",
                )
            )
    return checks


def current_install_command() -> str | None:
    """This copy's vmbridge command, without creating the state folder."""

    recorded = _recorded_cli()
    if recorded:
        return recorded
    argv0 = sys.argv[0]
    if os.path.basename(argv0) in _CLI_NAMES and os.path.isfile(argv0) and os.access(argv0, os.X_OK):
        return os.path.realpath(argv0)
    for name in _CLI_NAMES:
        found = shutil.which(name)
        if found:
            return os.path.realpath(found)
    return None


def _recorded_cli() -> str | None:
    from .brand import first_env
    from .paths import APP_NAME, LEGACY_APP_NAME

    override = first_env("VMBRIDGE_HOME", "PARALLELS_MCP_HOME")
    if override:
        candidates = [os.path.join(os.path.expanduser(override), "install.json")]
    else:
        base = os.path.join(os.path.expanduser("~"), "Library", "Application Support")
        candidates = [
            os.path.join(base, APP_NAME, "install.json"),
            os.path.join(base, LEGACY_APP_NAME, "install.json"),
        ]
    for path in candidates:
        try:
            with open(path, encoding="utf-8") as handle:
                data = json.loads(handle.read())
        except (OSError, json.JSONDecodeError, UnicodeError):
            continue
        cli = data.get("cli") if isinstance(data, dict) else None
        if isinstance(cli, str) and os.path.isfile(cli) and os.access(cli, os.X_OK):
            return os.path.realpath(cli)
    return None


def _check_client(agent_id: str, label: str, home: str | None, install: str | None) -> DoctorCheck:
    path = connect.resolve_config_path(agent_id, home)
    if not path:
        return DoctorCheck(name=label, status="WARN", detail=f"Config path is unknown. {_fix(agent_id)}")
    try:
        text = connect.read_config_text(path)
    except connect.ConfigError as exc:
        return DoctorCheck(name=label, status="FAIL", detail=f"{path} does not parse ({_one_line(str(exc))}). {_fix(agent_id)}")
    except OSError as exc:
        return DoctorCheck(name=label, status="WARN", detail=f"Could not read {path} ({_one_line(str(exc))}). {_fix(agent_id)}")
    if text is None:
        return DoctorCheck(name=label, status="WARN", detail=f"Config not found at {path}. {_fix(agent_id)}")
    try:
        data = _load_client_config(agent_id, text)
        match = _matching_server(agent_id, data, install)
    except connect.ConfigError as exc:
        return DoctorCheck(name=label, status="FAIL", detail=f"{path} does not parse ({_one_line(str(exc))}). {_fix(agent_id)}")
    if match is None:
        extra = ""
        if agent_id == "claude-code":
            extra = (
                " This file is Claude Code, not the Claude desktop app;"
                " a desktop connection does not show up here."
            )
        return DoctorCheck(
            name=label,
            status="WARN",
            detail=f"{path} parses, and it has no VMBridge server.{extra} {_fix(agent_id)}",
        )
    ok, described = match
    if ok:
        return DoctorCheck(name=label, status="PASS", detail=f"{path} runs this install ({described}).")
    if install:
        return DoctorCheck(
            name=label,
            status="WARN",
            detail=f"{path} runs {described}, not this install ({install}). {_fix(agent_id)}",
        )
    return DoctorCheck(
        name=label,
        status="WARN",
        detail=f"{path} runs {described}. This copy could not find its own vmbridge command to compare. {_fix(agent_id)}",
    )


def _load_client_config(agent_id: str, text: str) -> Any:
    impl = connect._impl(agent_id)
    if impl.fmt == "json":
        body = text[1:] if text.startswith("\ufeff") else text
        if connect._strip_jsonc(body).strip() == "":
            return {}
        return connect._loads_jsonc(body)
    if not text.strip():
        return {}
    if connect._tomllib is not None:
        try:
            data = connect._tomllib.loads(text)
        except connect._tomllib.TOMLDecodeError as exc:
            raise connect.ConfigError(f"not valid TOML: {exc}") from None
        if not isinstance(data, dict):
            raise connect.ConfigError("not valid TOML")
        return data
    connect._toml_scan(text)
    return _toml_string_tables(text)


def _toml_string_tables(text: str) -> dict[str, dict[str, dict[str, str]]]:
    """``[table.name]`` string assignments, for Python 3.10 where tomllib is absent."""

    tables: dict[str, dict[str, dict[str, str]]] = {}
    current: dict[str, str] | None = None
    for line in text.splitlines():
        header = _TOML_HEADER.match(line)
        if header:
            table, name = header.group(1), header.group(2)
            current = tables.setdefault(table, {}).setdefault(name, {})
            continue
        if current is None or line.strip().startswith("["):
            if line.strip().startswith("["):
                current = None
            continue
        assignment = _TOML_ASSIGN.match(line)
        if not assignment:
            continue
        key = assignment.group(1)
        quoted, literal = assignment.group(2), assignment.group(3)
        current[key] = _unescape_toml(quoted) if quoted is not None else literal
    return tables


def _unescape_toml(value: str) -> str:
    return (
        value.replace(r"\\", "\0")
        .replace(r"\"", '"')
        .replace(r"\n", "\n")
        .replace(r"\t", "\t")
        .replace("\0", "\\")
    )


def _matching_server(agent_id: str, data: Any, install: str | None) -> tuple[bool, str] | None:
    """The first server entry that runs this install, or one mismatch, or None."""

    mismatch: tuple[bool, str] | None = None
    for name in _SERVER_NAMES:
        entry = _server_entry(agent_id, data, name)
        if entry is None:
            continue
        verdict = _points_at_install(entry, install)
        if verdict[0]:
            return verdict
        mismatch = mismatch or verdict
    return mismatch


def _server_entry(agent_id: str, data: Any, name: str) -> dict | None:
    impl = connect._impl(agent_id)
    if not isinstance(data, dict):
        raise connect.ConfigError("the file is not an object")
    if impl.fmt == "json":
        container = connect._navigate(data, impl.container)
    else:
        container = data.get(impl.container[0])
    if container is None:
        return None
    if not isinstance(container, dict) or name not in container:
        return None
    entry = container[name]
    if not isinstance(entry, dict):
        raise connect.ConfigError(f"{name} is not a server object")
    return entry


def _points_at_install(entry: dict, install: str | None) -> tuple[bool, str]:
    for key in _URL_KEYS:
        url = entry.get(key)
        if isinstance(url, str) and url.strip():
            return _local_mcp(url), url.strip()
    command = entry.get("command")
    if not isinstance(command, str) or not command.strip():
        return False, "no command"
    described = command.strip()
    tokens = [described]
    args = entry.get("args")
    if isinstance(args, list):
        tokens.extend(arg.strip() for arg in args if isinstance(arg, str) and arg.strip())
    if install and any(_same_executable(token, install) for token in tokens):
        return True, described
    if _runs_this_package(described, args):
        return True, described
    resolved = shutil.which(described) if os.path.basename(described) == described else None
    if resolved and install and os.path.realpath(resolved) != os.path.realpath(install):
        described = f"{command.strip()} ({os.path.realpath(resolved)})"
    return False, described


def _runs_this_package(command: str, args: Any) -> bool:
    """`<this copy's Python> [-B -P] -m parallels_mcp`: what `vmbridge connect` writes when no vmbridge is on PATH."""

    if not isinstance(args, list) or os.path.sep not in command or not os.path.isfile(command):
        return False
    try:
        if not os.path.samefile(command, sys.executable):
            return False
    except OSError:
        return False
    words = [arg.strip() for arg in args if isinstance(arg, str)]
    return any(words[i] == "-m" and words[i + 1] == "parallels_mcp" for i in range(len(words) - 1))


def _same_executable(token: str, install: str) -> bool:
    install_real = os.path.realpath(install)
    if os.path.sep in token or (os.path.altsep and os.path.altsep in token):
        return os.path.isfile(token) and os.path.realpath(token) == install_real
    if os.path.basename(token) not in _CLI_NAMES:
        return False
    found = shutil.which(token)
    return bool(found) and os.path.realpath(found) == install_real


def _local_mcp(url: str) -> bool:
    parsed = urllib.parse.urlparse(url.strip())
    host = (parsed.hostname or "").lower()
    if parsed.scheme not in {"http", "https"} or host not in {"127.0.0.1", "localhost", "::1"}:
        return False
    path = parsed.path.rstrip("/") or "/"
    return path == "/mcp" or path.endswith("/mcp")


def _fix(agent_id: str) -> str:
    return f"Fix: vmbridge connect {agent_id}"


def _one_line(text: str) -> str:
    return " ".join(text.split())


_TOML_HEADER = re.compile(r"^[ \t]*\[([A-Za-z0-9_-]+)\.([A-Za-z0-9_-]+)\][ \t]*(?:#.*)?$")
_TOML_ASSIGN = re.compile(
    r"""^[ \t]*([A-Za-z0-9_-]+)[ \t]*=[ \t]*(?:"((?:\\.|[^"\\])*)"|'([^']*)')[ \t]*(?:#.*)?$"""
)


async def check_guest(guest: GuestService, vm_name: str) -> list[DoctorCheck]:
    """Execute guest-level diagnostics inside a specific Parallels VM."""
    checks: list[DoctorCheck] = []
    is_win = await guest.vms.is_windows(vm_name)

    # Helper for running guest command safely
    async def _exec(cmd: list[str]) -> tuple[bool, str]:
        if is_win:
            full_cmd = ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", " ".join(cmd)]
        else:
            full_cmd = list(cmd)
        try:
            res = await guest.execute(vm_name, full_cmd, timeout=15.0)
            out = (res.stdout or res.stderr or "").strip()
            return res.ok, out
        except Exception as exc:
            return False, str(exc)

    # 1. OS & Kernel Check
    if is_win:
        ok, out = await _exec(["Write-Output", "(Get-CimInstance Win32_OperatingSystem).Caption"])
        checks.append(DoctorCheck(name="Guest OS", status="PASS" if ok else "WARN", detail=f"Windows ({out or 'unknown'})"))
    else:
        ok, out = await _exec(["uname", "-srm"])
        checks.append(DoctorCheck(name="Guest OS", status="PASS" if ok else "WARN", detail=f"Linux ({out or 'unknown'})"))

    # 2. Python Version Check
    ok, out = await _exec(["python3", "--version"] if not is_win else ["python.exe", "--version"])
    if ok and out:
        checks.append(DoctorCheck(name="Python Runtime", status="PASS", detail=out))
    else:
        checks.append(DoctorCheck(name="Python Runtime", status="WARN", detail="python not found in guest PATH"))

    # 3. Node.js Version Check
    ok, out = await _exec(["node", "-v"])
    if ok and out.startswith("v"):
        checks.append(DoctorCheck(name="Node.js Runtime", status="PASS", detail=out))
    else:
        checks.append(DoctorCheck(name="Node.js Runtime", status="WARN", detail="node not found in guest PATH"))

    # 4. Git CLI Check
    ok, out = await _exec(["git", "--version"])
    if ok:
        checks.append(DoctorCheck(name="Git CLI", status="PASS", detail=out))
    else:
        checks.append(DoctorCheck(name="Git CLI", status="WARN", detail="git not found in guest"))

    # 5. OS-Specific checks
    if is_win:
        # Check ExecutionPolicy
        ok, out = await _exec(["Get-ExecutionPolicy"])
        if ok and ("bypass" in out.lower() or "unrestricted" in out.lower()):
            checks.append(DoctorCheck(name="PowerShell ExecutionPolicy", status="PASS", detail=f"ExecutionPolicy: {out}"))
        else:
            checks.append(DoctorCheck(name="PowerShell ExecutionPolicy", status="WARN", detail=f"ExecutionPolicy is '{out}'. Run 'vm_optimize_windows' to set Bypass."))

        # Check Defender Exclusions
        ok, out = await _exec(["(Get-MpPreference).ExclusionPath"])
        if ok and out:
            checks.append(DoctorCheck(name="Windows Defender Exclusions", status="PASS", detail="Defender path exclusions configured."))
        else:
            checks.append(DoctorCheck(name="Windows Defender Exclusions", status="WARN", detail="No Defender exclusions found. Consider 'vm_optimize_windows' to prevent file locking."))
    else:
        # Linux glibc check
        ok, out = await _exec(["ldd", "--version"])
        first_line = out.splitlines()[0] if out else "unknown"
        checks.append(DoctorCheck(name="Linux C Library", status="PASS" if ok else "WARN", detail=first_line))

        # Check build-essential / gcc
        ok, out = await _exec(["gcc", "--version"])
        if ok:
            gcc_ver = out.splitlines()[0] if out else "installed"
            checks.append(DoctorCheck(name="Build Tools (gcc)", status="PASS", detail=gcc_ver))
        else:
            checks.append(DoctorCheck(name="Build Tools (gcc)", status="WARN", detail="gcc not found; required for native builds"))

        family = await guest.vms.os_family(vm_name)
        if family == "linux":
            checks.extend(await _linux_desktop_checks(guest, vm_name, _exec))

    return checks


async def _linux_desktop_checks(guest: GuestService, vm_name: str, _exec) -> list[DoctorCheck]:
    """wmctrl, a clipboard tool, and a logged-in desktop. Linux guests only."""

    checks: list[DoctorCheck] = []
    try:
        session = await guest.session(vm_name)
    except Exception as exc:
        checks.append(DoctorCheck(name="Desktop session", status="WARN", detail=f"Could not check the guest session: {exc}"))
    else:
        if session is not None and session.signed_in:
            kind = session.session_type if session.session_type != "-" else "desktop"
            checks.append(DoctorCheck(name="Desktop session", status="PASS", detail=f"{session.user} is logged in ({kind})."))
        else:
            checks.append(
                DoctorCheck(
                    name="Desktop session",
                    status="WARN",
                    detail=f"{NO_DESKTOP_SESSION}. vm_windows and vm_clipboard need a logged-in guest desktop.",
                )
            )

    ok, out = await _exec(["bash", "-lc", "command -v wmctrl || true"])
    found = out.strip().splitlines()[-1] if ok and out.strip() else ""
    if found:
        checks.append(DoctorCheck(name="Window list (wmctrl)", status="PASS", detail=found))
    else:
        checks.append(DoctorCheck(name="Window list (wmctrl)", status="WARN", detail=WMCTRL_INSTALL))

    ok, out = await _exec(["bash", "-lc", "command -v wl-paste || command -v xclip || command -v xsel || true"])
    found = out.strip().splitlines()[-1] if ok and out.strip() else ""
    if found:
        checks.append(DoctorCheck(name="Clipboard tools", status="PASS", detail=found))
    else:
        checks.append(DoctorCheck(name="Clipboard tools", status="WARN", detail=CLIPBOARD_INSTALL))
    return checks


async def run_doctor_report(guest: GuestService | None = None, vm: str | None = None) -> DoctorReport:
    """Run full diagnostic checks returning a structured DoctorReport."""
    host_checks = await check_host()
    guest_checks: list[DoctorCheck] = []

    if guest and vm:
        try:
            guest_checks = await check_guest(guest, vm)
        except Exception as exc:
            guest_checks.append(DoctorCheck(name="Guest Diagnostics", status="FAIL", detail=f"Error inspecting guest: {exc}"))

    has_fail = any(c.status == "FAIL" for c in host_checks + guest_checks)
    return DoctorReport(
        all_ok=not has_fail,
        host_checks=host_checks,
        guest_checks=guest_checks,
    )


async def run_doctor() -> int:
    """Run diagnostic checks on the host environment and Parallels setup for CLI."""
    report = await run_doctor_report()

    print("VMBridge for Parallels Desktop — Diagnostic Doctor")
    print("=" * 50)
    for c in report.host_checks:
        print(f" [{c.status}] {c.name}: {c.detail}")
    print("=" * 50)
    if report.all_ok:
        print("Status: READY - All essential checks passed.")
        return 0
    else:
        print("Status: ATTENTION - Some pre-flight checks failed. Review details above.")
        return 1
