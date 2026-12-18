"""Read-only VM discovery and status normalization."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
import re
from typing import Any

from pydantic import BaseModel, ConfigDict

from .prl import run_prlctl_json


Runner = Callable[..., Awaitable[Any]]


class VmError(RuntimeError):
    """Base error for VM lookup failures."""


class VmNotFoundError(VmError):
    """Raised when a requested VM name or UUID is not registered."""


class AmbiguousVmError(VmError):
    """Raised when a friendly VM name matches more than one VM."""


class VmSummary(BaseModel):
    """Compact VM data suitable for an MCP tool result."""

    model_config = ConfigDict(extra="forbid")

    uuid: str
    name: str
    status: str
    ip_address: str | None = None


class VmStatus(VmSummary):
    """Detailed, bounded VM status returned by ``vm_status``."""

    os: str | None = None
    os_family: str | None = None
    vm_type: str | None = None
    uptime_seconds: int | None = None
    lifetime_uptime_seconds: int | None = None
    home_path: str | None = None
    guest_tools_state: str | None = None
    guest_tools_version: str | None = None
    ip_addresses: list[str] = []
    cpus: int | None = None
    memory_mb: int | None = None
    network: str | None = None
    description: str | None = None
    shared_clipboard: str | None = None
    optical_discs: dict[str, dict[str, Any]] = {}
    architecture: str | None = None
    network_condition: dict[str, Any] = {}


def _strip_uuid(value: Any) -> str:
    return str(value or "").strip().strip("{}").lower()


def _string(value: Any) -> str | None:
    if value is None or value == "":
        return None
    return str(value)


def _ip_address(value: Any) -> str | None:
    value = _string(value)
    return None if value in (None, "-") else value


def usable_ipv4(addresses: list[str] | None) -> str | None:
    """First IPv4 another machine can connect to.

    Link-local ``169.254.0.0/16`` and every IPv6 address show up before DHCP
    has finished, and neither is an address an agent can use to reach the guest.
    """

    for raw in addresses or []:
        ip = str(raw).strip()
        if not ip or ":" in ip or ip.startswith("169.254."):
            continue
        parts = ip.split(".")
        if len(parts) != 4:
            continue
        try:
            numbers = [int(part) for part in parts]
        except ValueError:
            continue
        if any(number < 0 or number > 255 for number in numbers) or numbers[0] == 0:
            continue
        return ip
    return None


def _int_or_none(value: Any) -> int | None:
    try:
        return None if value in (None, "") else int(value)
    except (TypeError, ValueError):
        return None


def _as_rows(payload: Any) -> list[dict[str, Any]]:
    if not isinstance(payload, list) or not all(isinstance(row, dict) for row in payload):
        raise VmError("Parallels returned an unexpected VM list shape")
    return payload


def _summary_from_row(row: dict[str, Any]) -> VmSummary:
    """Normalize compact and detailed Parallels VM row field names."""

    uuid = _string(row.get("uuid") or row.get("ID"))
    name = _string(row.get("name") or row.get("Name"))
    status = _string(row.get("status") or row.get("State"))
    if not uuid or not name or not status:
        raise VmError("Parallels returned a VM row missing uuid, name, or status")
    return VmSummary(
        uuid=_strip_uuid(uuid),
        name=name,
        status=status,
        ip_address=_ip_address(row.get("ip_configured") or row.get("IP_ADDR")),
    )


# Parallels OS ids (``prlctl create --distribution list``) by family.
_LINUX_IDS = {
    "linux", "linux-2.4", "linux-2.6", "rhel", "rhel7", "suse", "debian", "fedora-core", "fc", "xandros",
    "ubuntu", "elementary", "mandriva", "mandrake", "centos", "centos7", "psbm", "redhat", "opensuse",
    "mageia", "mint", "kali", "manjaro", "zorin", "fedora", "arch", "nixos", "alma", "rocky",
}
_MACOS_IDS = {"macosx", "macos", "tiger", "leopard", "snowleopard", "macos-10.4", "macos-10.5", "macos-10.6"}
# Words that identify a family in a VM *name* when the OS id is unknown.
_LINUX_WORDS = ("linux", "ubuntu", "debian", "fedora", "centos", "rhel", "suse", "kali", "mint", "manjaro", "nixos", "arch linux")
_MACOS_WORDS = ("macos", "mac os", "osx", "sequoia", "sonoma", "ventura", "tahoe")


def os_family_of(os_id: str | None, name: str | None = None) -> str:
    """Map a Parallels OS id (``win-11``, ``ubuntu``, ``macosx``) or VM name to a family."""

    value = (os_id or "").strip().lower()
    if value:
        if value == "win" or value.startswith("win-"):
            return "windows"
        if value in _MACOS_IDS or value.startswith("macos"):
            return "macos"
        if value in _LINUX_IDS or value.split("-")[0] in _LINUX_IDS:
            return "linux"
        return "other"
    lowered = (name or "").lower()
    words = set(re.split(r"[^a-z0-9]+", lowered))
    if "windows" in lowered or words & {"win", "win10", "win11", "win7"}:
        return "windows"
    if any(word in lowered for word in _MACOS_WORDS):
        return "macos"
    if any(word in lowered for word in _LINUX_WORDS):
        return "linux"
    return "other"


def _ip_addresses(row: dict[str, Any]) -> list[str]:
    network = row.get("Network")
    if not isinstance(network, dict):
        return []
    ips: list[str] = []
    for entry in network.get("ipAddresses") or []:
        if isinstance(entry, dict) and entry.get("ip"):
            ips.append(str(entry["ip"]))
    # IPv4 first, link-local last
    return sorted(ips, key=lambda ip: (":" in ip, ip.startswith("fe80")))


def _status_from_row(row: dict[str, Any]) -> VmStatus:
    summary = _summary_from_row(row)
    guest_tools = row.get("GuestTools")
    if not isinstance(guest_tools, dict):
        guest_tools = {}
    hardware = row.get("Hardware") if isinstance(row.get("Hardware"), dict) else {}
    cpu = hardware.get("cpu") if isinstance(hardware.get("cpu"), dict) else {}
    memory = hardware.get("memory") if isinstance(hardware.get("memory"), dict) else {}
    net0 = hardware.get("net0") if isinstance(hardware.get("net0"), dict) else {}
    sharing = row.get("Miscellaneous Sharing") if isinstance(row.get("Miscellaneous Sharing"), dict) else {}
    ips = _ip_addresses(row)
    os_id = _string(row.get("OS") or row.get("os"))
    memory_size = str(memory.get("size") or "")
    lifetime = _int_or_none(row.get("Uptime") or row.get("uptime_seconds") or row.get("lifetime_uptime_seconds"))
    return VmStatus(
        **{**summary.model_dump(), "ip_address": summary.ip_address or (ips[0] if ips else None)},
        os=os_id,
        os_family=os_family_of(os_id, summary.name),
        vm_type=_string(row.get("Type")),
        # Parallels' Uptime counter is lifetime, not this boot. It stays null
        # here; vm_status fills uptime_seconds from the guest when that probe works.
        uptime_seconds=None,
        lifetime_uptime_seconds=lifetime,
        home_path=_string(row.get("Home") or row.get("home_path")),
        guest_tools_state=_string(guest_tools.get("state")),
        guest_tools_version=_string(guest_tools.get("version")),
        ip_addresses=ips,
        cpus=_int_or_none(cpu.get("cpus")),
        memory_mb=_int_or_none(memory_size.rstrip("Mb").rstrip("MB")) if memory_size else None,
        network=_string(net0.get("type")),
        description=_string(row.get("Description")),
        shared_clipboard=_string(sharing.get("Shared clipboard mode")),
        optical_discs={k: v for k, v in hardware.items() if k.startswith("cdrom") and isinstance(v, dict)},
        architecture=_string(row.get("Architecture") or row.get("arch") or cpu.get("arch")),
        network_condition=row.get("Network conditioner", row.get("Network Conditioner", {})) if isinstance(row.get("Network conditioner", row.get("Network Conditioner", {})), dict) else {},
    )


def boot_uptime_script(family: str) -> str | None:
    """A short guest command that prints this boot's uptime in whole seconds."""

    if family == "linux":
        return "cut -d. -f1 /proc/uptime"
    if family == "macos":
        return (
            "boot=$(sysctl -n kern.boottime 2>/dev/null | sed -n 's/.*sec = \\([0-9][0-9]*\\).*/\\1/p'); "
            "now=$(date +%s); if [ -n \"$boot\" ]; then echo $((now - boot)); fi"
        )
    if family == "windows":
        return (
            "[int]((Get-Date).ToUniversalTime() - "
            "(Get-CimInstance Win32_OperatingSystem).LastBootUpTime.ToUniversalTime()).TotalSeconds"
        )
    return None


def parse_boot_uptime(text: str) -> int | None:
    """The last all-digit line of a boot-uptime probe, or None."""

    for line in reversed((text or "").replace("\r", "").splitlines()):
        token = line.strip()
        if token.isdigit():
            return int(token)
    return None


class VmService:
    """Use the Parallels read APIs without exposing their raw output to tools."""

    def __init__(self, runner: Runner = run_prlctl_json, *, timeout: float = 30.0) -> None:
        self._runner = runner
        self._timeout = timeout
        self._families: dict[str, str] = {}
        self._resolved: dict[str, tuple[float, str]] = {}

    async def list_vms(self) -> list[VmSummary]:
        payload = await self._runner("list", "-a", "-j", timeout=self._timeout)
        return [_summary_from_row(row) for row in _as_rows(payload)]

    async def resolve(self, name_or_uuid: str) -> str:
        key = name_or_uuid.strip()
        if not key:
            raise VmNotFoundError("VM name or UUID cannot be empty")

        import time

        cached = self._resolved.get(key)
        if cached and time.monotonic() - cached[0] < 2:
            return cached[1]
        vms = await self.list_vms()
        for item in vms:
            self._resolved[item.uuid] = (time.monotonic(), item.uuid)
        normalized_key = _strip_uuid(key)
        uuid_matches = [vm for vm in vms if vm.uuid == normalized_key]
        if uuid_matches:
            return uuid_matches[0].uuid

        name_matches = [vm for vm in vms if vm.name == key]
        if len(name_matches) == 1:
            self._resolved[key] = (time.monotonic(), name_matches[0].uuid)
            return name_matches[0].uuid
        if len(name_matches) > 1:
            raise AmbiguousVmError(
                f"VM name {key!r} is ambiguous; use a UUID: "
                + ", ".join(vm.uuid for vm in name_matches)
            )

        known = ", ".join(sorted(vm.name for vm in vms)) or "none"
        raise VmNotFoundError(f"No VM named or identified by {key!r}. Registered VMs: {known}")

    async def status(self, name_or_uuid: str) -> VmStatus:
        uuid = await self.resolve(name_or_uuid)
        payload = await self._runner("list", "-i", "-j", uuid, timeout=self._timeout)
        rows = _as_rows(payload)
        if not rows:
            raise VmError(f"Parallels returned no status for VM {uuid}")
        return _status_from_row(rows[0])

    async def inventory(self) -> list[VmStatus]:
        """Every registered VM with OS, Tools state and guest IPs, in one prlctl call."""

        payload = await self._runner("list", "-a", "-i", "-j", timeout=self._timeout)
        return [_status_from_row(row) for row in _as_rows(payload)]

    async def os_family(self, name_or_uuid: str) -> str:
        """``windows``, ``macos``, ``linux`` or ``other`` (cached per VM)."""

        key = _strip_uuid(name_or_uuid)
        cached = self._families.get(key)
        if cached:
            return cached
        family = "other"
        try:
            st = await self.status(name_or_uuid)
            family = os_family_of(st.os, st.name)
            self._families[st.uuid] = family
        except Exception:
            name = name_or_uuid
            try:
                for v in await self.list_vms():
                    if v.uuid == key or v.name == name_or_uuid:
                        name = v.name
                        key = v.uuid
                        break
            except Exception:
                pass
            family = os_family_of(None, name)
            if family == "other":
                # Historical default of this project: unknown guests were treated
                # as Windows. Keep that for names we cannot classify at all.
                family = "windows"
            return family  # a guess from the name: not cached, ask Parallels again next time
        self._families[key] = family
        return family

    async def is_windows(self, name_or_uuid: str) -> bool:
        """Return True if the guest OS is Windows."""

        return await self.os_family(name_or_uuid) == "windows"
