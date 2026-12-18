"""The background daemon: MCP over HTTP for agents inside VMs, plus the native app's API.

* ``/mcp``  MCP streamable HTTP. Bound to 127.0.0.1 and to the Mac's address on
  the Parallels Shared (and Host-Only) networks, so a VM can reach it at e.g.
  ``http://10.211.55.2:7865/mcp``. Every request needs ``Authorization: Bearer``
  with either a per-VM token (an agent inside that VM, which can then only act on
  its own VM) or the host token (agents on this Mac).
* ``/api``  The control API used by the native app (docs/CONTROL_API.md). Only
  answered on 127.0.0.1, with the control token from ``daemon.json``.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import ipaddress
import json
import logging
import os
from pathlib import Path
import plistlib
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import time
from typing import Any, Iterable

from . import __version__
from .brand import CLI_ALIASES, CLI_COMMAND, first_env
from .credentials import note_secret
from .launch import module_command
from .paths import daemon_info_path, state_dir, write_private
from .policy import tokens_match

logger = logging.getLogger("parallels_mcp.daemon")

LAUNCH_AGENT_LABEL = "com.vmbridge.daemon"
LEGACY_LAUNCH_AGENT_LABEL = "io.github.parallels-pro-mcp.daemon"


# -- network ---------------------------------------------------------------------


_NETWORK_CACHE: tuple[float, list[ipaddress.IPv4Interface]] | None = None


def parallels_host_networks(*, max_age: float = 30.0) -> list[ipaddress.IPv4Interface]:
    """The Mac's address and subnet on each Parallels virtual network (Shared, then Host-Only).

    Cached briefly: the app asks for a VM's inside-agent URLs while its window is open.
    """

    global _NETWORK_CACHE
    if _NETWORK_CACHE and time.monotonic() - _NETWORK_CACHE[0] < max_age:
        return list(_NETWORK_CACHE[1])
    networks: list[ipaddress.IPv4Interface] = []
    for network in ("Shared", "Host-Only"):
        try:
            out = subprocess.run(
                ["prlsrvctl", "net", "info", network, "-j"], capture_output=True, text=True, timeout=10
            ).stdout
            adapter = json.loads(out or "{}").get("Parallels adapter") or {}
            ip = adapter.get("IPv4 address")
            if ip:
                ipaddress.IPv4Address(ip)  # a bare address, not "10.0.0.1/24"
                networks.append(ipaddress.IPv4Interface(f"{ip}/{adapter.get('IPv4 subnet mask') or '255.255.255.0'}"))
        except (OSError, ValueError, AttributeError, subprocess.SubprocessError):
            continue
    _NETWORK_CACHE = (time.monotonic(), list(networks))
    return networks


def parallels_host_addresses(*, max_age: float = 30.0) -> list[str]:
    """The Mac's IPv4 address on each Parallels virtual network (Shared, Host-Only)."""

    return [str(network.ip) for network in parallels_host_networks(max_age=max_age)]


def listen_addresses(*, max_age: float = 0.0) -> tuple[list[str], list[str]]:
    """Addresses to bind, and warnings the operator should see.

    The safe default is 127.0.0.1 plus the Mac's addresses on Parallels Shared and
    Host-Only. ``PARALLELS_MCP_BIND`` overrides that with a comma-separated list.
    Each entry is an IP address, ``loopback``, or ``parallels``. ``0.0.0.0`` /
    ``all`` listens on every interface and is never the default: it is accepted
    only when set explicitly, and it is always warned about.

    127.0.0.1 is kept even when the override forgets it, because the native app's
    control API is loopback-only. Binding ``0.0.0.0`` already includes loopback.
    """

    warnings: list[str] = []
    raw = first_env("VMBRIDGE_BIND", "PARALLELS_MCP_BIND")
    hosts: list[str] = []
    if not raw:
        hosts = ["127.0.0.1", *parallels_host_addresses(max_age=max_age)]
        if hosts == ["127.0.0.1"]:
            warnings.append(
                "No Parallels Shared or Host-Only address was found, so the daemon is listening on "
                "127.0.0.1 only. Agents inside VMs cannot connect until that virtual network is up. "
                "Set PARALLELS_MCP_BIND to an explicit address if prlsrvctl cannot see it."
            )
    else:
        for part in (piece.strip() for piece in raw.split(",")):
            if not part:
                continue
            lowered = part.lower()
            if lowered in {"loopback", "localhost"}:
                hosts.append("127.0.0.1")
            elif lowered in {"parallels", "shared", "host-only"}:
                hosts.extend(parallels_host_addresses(max_age=max_age))
            elif lowered in {"all", "*", "0.0.0.0", "::"}:
                address = "::" if lowered == "::" else "0.0.0.0"
                hosts.append(address)
                warnings.append(
                    f"PARALLELS_MCP_BIND={part} listens on every interface ({address}). "
                    "The safe default is 127.0.0.1 plus the Parallels Shared and Host-Only addresses."
                )
            else:
                try:
                    ipaddress.ip_address(part)
                except ValueError:
                    warnings.append(f"Ignoring invalid PARALLELS_MCP_BIND entry {part!r}.")
                    continue
                hosts.append(part)
    deduped: list[str] = []
    for host in hosts:
        if host not in deduped:
            deduped.append(host)
    if not deduped:
        deduped = ["127.0.0.1"]
        warnings.append("PARALLELS_MCP_BIND did not name a usable address; listening on 127.0.0.1 only.")
    if "0.0.0.0" not in deduped and "::" not in deduped and "127.0.0.1" not in deduped:
        deduped.insert(0, "127.0.0.1")
        warnings.append("Also listening on 127.0.0.1 so this Mac's app can reach the control API.")
    return deduped, warnings


def open_listen_sockets(port: int, hosts: list[str]) -> tuple[list[socket.socket], list[str]]:
    """Bind ``port`` on each address. Loopback failure aborts; the others are skipped."""

    sockets: list[socket.socket] = []
    bound: list[str] = []
    for host in hosts:
        sock = socket.socket(socket.AF_INET6 if ":" in host else socket.AF_INET, socket.SOCK_STREAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        if ":" in host:
            sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
        try:
            sock.bind((host, port))
        except OSError as exc:
            sock.close()
            if host == "127.0.0.1":
                raise SystemExit(f"Port {port} is in use on 127.0.0.1 ({exc}). Set another with PARALLELS_MCP_PORT.") from exc
            logger.warning("Could not listen on %s:%s (%s); agents on that interface cannot connect.", host, port, exc)
            continue
        sock.listen(128)
        sock.set_inheritable(True)
        sockets.append(sock)
        bound.append(host)
    return sockets, bound


def configured_port() -> int:
    from .policy import PolicyStore

    return int(first_env("VMBRIDGE_PORT", "PARALLELS_MCP_PORT") or PolicyStore().load().daemon_port or 7865)


def inside_urls(port: int | None = None, vm_addresses: Iterable[str] | None = None) -> list[str]:
    """URLs a VM uses to reach the daemon: the running daemon's port (it may have been
    started with --port), else the configured one.

    ``vm_addresses``: the VM's own addresses. Then only the networks the VM is on are
    listed: a request that reaches another network's address through NAT arrives from
    an address that is not the VM's, and its token is refused.
    """

    if port is None:
        info = read_info() or {}
        running = info.get("port") if _pid_alive(info.get("pid")) else None
        port = running if isinstance(running, int) and 0 < running < 65536 else configured_port()
    networks = parallels_host_networks()
    if vm_addresses:
        mine: list[ipaddress.IPv4Interface] = []
        for network in networks:
            for address in vm_addresses:
                try:
                    if ipaddress.ip_address(address) in network.network:
                        mine.append(network)
                        break
                except ValueError:
                    continue
        networks = mine or networks  # not on a Parallels network (bridged?): offer them all
    return [f"http://{network.ip}:{port}/mcp" for network in networks]


def _is_loopback(address: str | None) -> bool:
    try:
        return address is not None and ipaddress.ip_address(address).is_loopback
    except ValueError:
        return False


# -- daemon.json ------------------------------------------------------------------


def read_info() -> dict[str, Any] | None:
    try:
        info = json.loads(daemon_info_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(info, dict):
        return None
    for key in ("control_token", "host_token"):
        value = info.get(key)
        if isinstance(value, str):
            note_secret(value)
    return info


def _valid_pid(value: Any) -> int | None:
    """A pid from a file: a positive int, never 0 or negative (those signal groups)."""

    if isinstance(value, bool):
        return None
    try:
        pid = int(value)
    except (TypeError, ValueError):
        return None
    return pid if pid > 0 else None


def _pid_alive(pid: int | None) -> bool:
    """Is ``pid`` running *and* still our daemon (not a recycled pid)?"""

    pid = _valid_pid(pid)
    if pid is None:
        return False
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    if pid == os.getpid():
        return True
    try:
        args = subprocess.run(["ps", "-ww", "-o", "args=", "-p", str(pid)], capture_output=True, text=True, timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        return True  # cannot tell; kill -0 said it exists
    markers = (CLI_COMMAND, *CLI_ALIASES, "parallels_mcp")
    return "daemon" in args and any(marker in args for marker in markers)


def daemon_status() -> dict[str, Any]:
    info = read_info() or {}
    alive = _pid_alive(info.get("pid"))
    agents = Path.home() / "Library" / "LaunchAgents"
    installed = any((agents / f"{label}.plist").exists() for label in (LAUNCH_AGENT_LABEL, LEGACY_LAUNCH_AGENT_LABEL))
    return {
        "running": alive,
        "pid": info.get("pid") if alive else None,
        "port": info.get("port"),
        "mcp_urls": info.get("mcp_urls") if alive else [],
        "started_at": info.get("started_at") if alive else None,
        "launch_agent_installed": installed,
        "log": str(state_dir() / "daemon.log"),
    }


# -- HTTP app -----------------------------------------------------------------------


class VmAddresses:
    """Which guest addresses belong to which VM, as Parallels Tools reports them.

    A VM token is accepted only from that VM's own addresses: a clone of the VM
    carries the same token inside its guest, and must not be able to use it.
    """

    def __init__(self, max_age: float = 30.0) -> None:
        self._max_age = max_age
        self._at = 0.0
        self._by_vm: dict[str, set[str]] = {}

    async def _refresh(self) -> None:
        from .prl import run_prlctl_json

        try:
            rows = await run_prlctl_json("list", "-a", "-f", "-o", "uuid,ip", "-j", timeout=15.0)
        except Exception as exc:
            logger.warning("Could not list VM addresses: %s", exc)
            rows = []
        by_vm: dict[str, set[str]] = {}
        for row in rows if isinstance(rows, list) else []:
            if isinstance(row, dict) and row.get("uuid"):
                by_vm[str(row["uuid"]).strip("{}").lower()] = set(str(row.get("ip") or "").split())
        self._by_vm = by_vm
        self._at = time.monotonic()

    async def belongs_to(self, uuid: str, address: str) -> bool:
        key = uuid.strip("{}").lower()
        if time.monotonic() - self._at > self._max_age:
            await self._refresh()
        if address in self._by_vm.get(key, set()):
            return True
        if time.monotonic() - self._at > 2.0:  # the VM may have just booted or renewed its lease
            await self._refresh()
        return address in self._by_vm.get(key, set())


class Guard:
    """ASGI middleware: bearer auth for /mcp, loopback + control token for /api."""

    def __init__(self, app: Any, *, control_token: str, host_token: str, vm_addresses: VmAddresses | None = None) -> None:
        from .policy import PolicyStore

        self.app = app
        self.control_token = control_token
        self.host_token = host_token
        note_secret(control_token)
        note_secret(host_token)
        self.policy = PolicyStore()
        self.vm_addresses = vm_addresses or VmAddresses()

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        # Lifespan has to reach the app so the server can start. Every other
        # non-HTTP scope (websocket included) used to be forwarded with no auth.
        if scope["type"] == "lifespan":
            await self.app(scope, receive, send)
            return
        if scope["type"] != "http":
            if scope["type"] == "websocket":
                await send({"type": "websocket.close", "code": 1008})
            return
        path: str = scope.get("path", "")
        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers", [])}
        auth = headers.get("authorization", "")
        token = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
        local = _is_loopback((scope.get("server") or ("", 0))[0])

        if path == "/health":
            await _json(send, 200, {"ok": True, "version": __version__})
            return
        if path.startswith("/api"):
            if not local:
                await _json(send, 403, {"error": "The control API is only available on 127.0.0.1."})
                return
            if not tokens_match(token, self.control_token):
                await _json(send, 401, {"error": "Missing or wrong control token (see daemon.json)."})
                return
            await self.app(scope, receive, send)
            return
        if path.startswith("/mcp"):
            if local and tokens_match(token, self.host_token):
                await self.app(scope, receive, send)
                return
            vm = self.policy.vm_for_token(token) if token else None
            if vm:
                client = (scope.get("client") or ("", 0))[0]
                if local or await self.vm_addresses.belongs_to(vm, client):
                    await self.app(scope, receive, send)
                    return
                await _json(
                    send,
                    403,
                    {"error": f"This token belongs to a different VM, so it only works from that VM's own network address "
                     f"(this request came from {client or 'an unknown address'}). Use the MCP URL shown for this VM. "
                     "If this VM is a clone, set up its agent again (VMBridge › VM › Agent Inside the VM) "
                     "so it gets a token of its own."},
                )
                return
            await _json(
                send,
                401,
                {"error": "This MCP endpoint needs 'Authorization: Bearer <token>'. Get a VM's token from the VMBridge app or: vmbridge agent token <vm>"},
                extra_headers=[(b"www-authenticate", b'Bearer realm="vmbridge"')],
            )
            return
        await _json(send, 404, {"error": "not found"})


async def _json(send: Any, status: int, body: dict[str, Any], *, extra_headers: list[tuple[bytes, bytes]] | None = None) -> None:
    payload = json.dumps(body).encode("utf-8")
    await send(
        {
            "type": "http.response.start",
            "status": status,
            "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(payload)).encode()), *(extra_headers or [])],
        }
    )
    await send({"type": "http.response.body", "body": payload})


def build_app(*, control_token: str, host_token: str, hosts: list[str], port: int) -> Any:
    from mcp.server.transport_security import TransportSecuritySettings

    from .control_api import routes
    from .server import mcp

    allowed_hosts = ["127.0.0.1:*", "localhost:*", "[::1]:*", *[f"{h}:*" for h in hosts]]
    security = TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=allowed_hosts,
        allowed_origins=[f"http://{h.split(':')[0]}:*" for h in allowed_hosts],
    )
    # ``host`` is not a listen address. In MCP SDK 2.0.0 ``streamable_http_app``
    # uses it only to pick default DNS-rebinding settings when ``transport_security``
    # is omitted, and this call always passes ``transport_security``. The sockets
    # are bound in ``serve`` / ``open_listen_sockets``. Passing 127.0.0.1 keeps the
    # argument from looking like a bind-all if a future SDK starts listening itself.
    app = mcp.streamable_http_app(streamable_http_path="/mcp", transport_security=security, host="127.0.0.1")
    app.router.routes.extend(routes())
    return Guard(app, control_token=control_token, host_token=host_token)


async def serve(*, port: int | None = None) -> None:
    import uvicorn

    logging.basicConfig(
        level=logging.DEBUG if first_env("VMBRIDGE_DEBUG", "PARALLELS_MCP_DEBUG") else logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        stream=sys.stderr,
    )
    existing = read_info()
    if existing and _pid_alive(existing.get("pid")) and existing.get("pid") != os.getpid():
        raise SystemExit(f"The daemon is already running (pid {existing['pid']}).")
    port = port or configured_port()
    hosts, bind_warnings = listen_addresses(max_age=0)
    for note in bind_warnings:
        logger.warning("%s", note)
    sockets, bound = open_listen_sockets(port, hosts)

    control_token = "pmcpc_" + secrets.token_urlsafe(32)
    host_token = "pmcph_" + secrets.token_urlsafe(32)
    note_secret(control_token)
    note_secret(host_token)
    info = {
        "pid": os.getpid(),
        "port": port,
        "started_at": datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
        "version": __version__,
        "control_token": control_token,
        "host_token": host_token,
        "mcp_urls": [f"http://{h}:{port}/mcp" for h in bound],
        "bound": bound,
    }
    write_private(daemon_info_path(), json.dumps(info, indent=2))
    from .services import get_services

    get_services().gate.http_only = True  # every caller of this process is an HTTP client
    app = build_app(control_token=control_token, host_token=host_token, hosts=bound, port=port)
    config = uvicorn.Config(app, log_level="warning", lifespan="on", timeout_graceful_shutdown=5)
    server = uvicorn.Server(config)
    logger.info("VMBridge daemon listening on %s", ", ".join(info["mcp_urls"]))

    try:
        await server.serve(sockets=sockets)
    finally:
        current = read_info()
        if current and current.get("pid") == os.getpid():
            try:
                daemon_info_path().unlink()
            except FileNotFoundError:
                pass
        try:
            from .services import get_services

            await get_services().native.close()
        except Exception:
            pass


# -- LaunchAgent ----------------------------------------------------------------------


def cli_command() -> list[str]:
    """How to launch this package's CLI from launchd or the native app."""

    try:
        record = json.loads((state_dir() / "install.json").read_text(encoding="utf-8"))
        recorded = record.get("cli") if isinstance(record, dict) else None
        if isinstance(recorded, str) and recorded and Path(recorded).exists():
            return [recorded]
    except (OSError, ValueError):
        pass
    for name in (CLI_COMMAND, *CLI_ALIASES):
        found = shutil.which(name)
        if found:
            return [found]
    # Last resort, and the command an agent runs when no `vmbridge` is on PATH.
    # The bundled interpreter needs -P so a checkout in the agent's working
    # directory cannot shadow the package inside the app.
    return module_command("parallels_mcp")


def install_launch_agent() -> dict[str, Any]:
    plist_path = Path.home() / "Library" / "LaunchAgents" / f"{LAUNCH_AGENT_LABEL}.plist"
    plist_path.parent.mkdir(parents=True, exist_ok=True)
    log = str(state_dir() / "daemon.log")
    plist = {
        "Label": LAUNCH_AGENT_LABEL,
        "ProgramArguments": [*cli_command(), "daemon", "run"],
        "RunAtLoad": True,
        "KeepAlive": {"SuccessfulExit": False},
        "ThrottleInterval": 10,
        "StandardOutPath": log,
        "StandardErrorPath": log,
        "EnvironmentVariables": {
            "PATH": "/usr/local/bin:/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin",
            # A `python -m` fallback must not import a checkout from launchd's
            # working directory, and neither should the SDK worker it starts.
            "PYTHONSAFEPATH": "1",
            "PYTHONNOUSERSITE": "1",
        },
        "ProcessType": "Background",
    }
    stop_daemon(quiet=True)
    plist_path.write_bytes(plistlib.dumps(plist))
    domain = f"gui/{os.getuid()}"
    subprocess.run(["launchctl", "bootout", f"{domain}/{LAUNCH_AGENT_LABEL}"], capture_output=True)
    subprocess.run(["launchctl", "bootout", f"{domain}/{LEGACY_LAUNCH_AGENT_LABEL}"], capture_output=True)
    result = subprocess.run(["launchctl", "bootstrap", domain, str(plist_path)], capture_output=True, text=True)
    if result.returncode != 0:
        return {"ok": False, "error": result.stderr.strip() or result.stdout.strip(), "plist": str(plist_path)}
    return {"ok": True, "plist": str(plist_path), "label": LAUNCH_AGENT_LABEL, "log": log}


def uninstall_launch_agent() -> dict[str, Any]:
    folder = Path.home() / "Library" / "LaunchAgents"
    removed = False
    for label in (LAUNCH_AGENT_LABEL, LEGACY_LAUNCH_AGENT_LABEL):
        subprocess.run(["launchctl", "bootout", f"gui/{os.getuid()}/{label}"], capture_output=True)
        plist_path = folder / f"{label}.plist"
        if plist_path.exists():
            plist_path.unlink()
            removed = True
    return {"ok": True, "removed": removed}


def stop_daemon(*, quiet: bool = False) -> dict[str, Any]:
    info = read_info() or {}
    pid = _valid_pid(info.get("pid"))
    plist_path = Path.home() / "Library" / "LaunchAgents" / f"{LAUNCH_AGENT_LABEL}.plist"
    if plist_path.exists():
        subprocess.run(["launchctl", "bootout", f"gui/{os.getuid()}/{LAUNCH_AGENT_LABEL}"], capture_output=True)
    if pid is not None and _pid_alive(pid):
        os.kill(pid, signal.SIGTERM)
        return {"ok": True, "stopped": pid}
    return {"ok": True, "stopped": None} if quiet else {"ok": True, "stopped": None, "note": "the daemon was not running"}
