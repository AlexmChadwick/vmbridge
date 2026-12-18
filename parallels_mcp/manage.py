"""VM instance lifecycle and hardware profile management."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
import json
from pathlib import Path

from pydantic import BaseModel, ConfigDict

from .guest import ps_quote, status_for_guest_exec
from .prl import CommandResult, PrlCommandError, run_prlctl
from .vm import VmService

Runner = Callable[..., Awaitable[CommandResult]]

KNOWN_NETWORK_PROFILES = {
    "off",
    "edge",
    "dsl",
    "3g",
    "100-percent-loss",
    "very-bad-net",
    "wifi",
}


class CloneResult(BaseModel):
    """Result of cloning a VM."""

    model_config = ConfigDict(extra="forbid")

    source_vm: str
    source_uuid: str
    name: str
    linked: bool
    message: str


class DeleteResult(BaseModel):
    """Result of deleting a VM."""

    model_config = ConfigDict(extra="forbid")

    vm: str
    uuid: str
    deleted: bool
    message: str


class HeadlessResult(BaseModel):
    """Result of setting headless startup view."""

    model_config = ConfigDict(extra="forbid")

    vm: str
    uuid: str
    headless: bool
    message: str


class NetworkConditionResult(BaseModel):
    """Result of configuring network conditioning."""

    model_config = ConfigDict(extra="forbid")

    vm: str
    uuid: str
    enabled: bool
    profile: str
    message: str


class WindowsOptimizationResult(BaseModel):
    """Result of optimizing Windows guest VM for testing and automation."""

    model_config = ConfigDict(extra="forbid")

    vm: str
    uuid: str
    defender_exclusions_added: list[str]
    process_exclusions_added: list[str]
    execution_policy: str
    message: str


class VmManagementService:
    """Handles VM cloning, deletion, and advanced hardware/profile configurations."""

    def __init__(self, vms: VmService, runner: Runner = run_prlctl) -> None:
        self._vms = vms
        self._runner = runner

    async def clone(
        self,
        vm: str,
        name: str,
        *,
        linked: bool = True,
        dst: str | Path | None = None,
        timeout: float = 300.0,
    ) -> CloneResult:
        """Clone an existing VM (linked or full clone)."""
        clean_name = name.strip()
        if not clean_name:
            raise ValueError("Clone VM name must not be empty.")

        all_vms = await self._vms.list_vms()
        if any(v.name.lower() == clean_name.lower() for v in all_vms):
            raise ValueError(f"A virtual machine named '{clean_name}' already exists.")

        uuid = await self._vms.resolve(vm)
        args: list[str] = ["clone", uuid, "--name", clean_name]
        if linked:
            args.append("--linked")
        if dst:
            args.extend(["--dst", str(Path(dst).resolve())])

        result = await self._runner(*args, timeout=timeout)
        if not result.ok:
            raise PrlCommandError(result)

        return CloneResult(
            source_vm=vm,
            source_uuid=uuid,
            name=clean_name,
            linked=linked,
            message=result.stdout.strip() or f"Successfully cloned '{vm}' to '{clean_name}'.",
        )

    async def delete(
        self,
        vm: str,
        *,
        confirm: bool = False,
        timeout: float = 120.0,
    ) -> DeleteResult:
        """Permanently delete a VM from disk."""
        if not confirm:
            raise ValueError(
                f"Deleting virtual machine '{vm}' is permanent and cannot be undone. "
                "You must pass confirm=True to confirm deletion."
            )

        uuid = await self._vms.resolve(vm)
        status = await self._vms.status(uuid)
        if status.status.lower() not in {"stopped", "suspended"}:
            raise RuntimeError(
                f"Cannot delete VM '{vm}' while it is running. Stop or suspend it first."
            )

        result = await self._runner("delete", uuid, timeout=timeout)
        if not result.ok:
            raise PrlCommandError(result)

        try:
            from .cleanup import purge
            await purge(uuid)
        except Exception:
            pass

        return DeleteResult(
            vm=vm,
            uuid=uuid,
            deleted=True,
            message=result.stdout.strip() or f"Successfully deleted VM '{vm}'.",
        )

    async def set_headless(
        self,
        vm: str,
        enabled: bool = True,
        *,
        timeout: float = 60.0,
    ) -> HeadlessResult:
        """Configure whether a VM starts in headless mode or as a window."""
        uuid = await self._vms.resolve(vm)
        view_mode = "headless" if enabled else "window"
        result = await self._runner("set", uuid, "--startup-view", view_mode, timeout=timeout)
        if not result.ok:
            raise PrlCommandError(result)

        return HeadlessResult(
            vm=vm,
            uuid=uuid,
            headless=enabled,
            message=result.stdout.strip() or f"Set startup-view to '{view_mode}' for '{vm}'.",
        )

    async def set_network_condition(
        self,
        vm: str,
        profile: str | None = None,
        *,
        timeout: float = 60.0,
    ) -> NetworkConditionResult:
        """Simulate degraded or throttled network profiles (edge, 3g, wifi, 100-percent-loss, off)."""
        uuid = await self._vms.resolve(vm)
        if profile is None:
            status = await self._vms.status(uuid)
            condition = status.network_condition
            enabled = str(condition.get("enabled", condition.get("state", "off"))).lower() in {"on", "yes", "true", "enabled"}
            current = str(condition.get("profile", "unknown" if enabled else "off"))
            return NetworkConditionResult(vm=vm, uuid=uuid, enabled=enabled, profile=current,
                                          message=f"Current network condition: {current}.")
        norm = profile.strip().lower()
        # Note: `prlctl set --help` documents --network-condition[-profile], but
        # prlctl 27 only accepts --network-conditioner[-profile] (verified live).

        if norm in ("off", "none", "disable", "disabled"):
            result = await self._runner("set", uuid, "--network-conditioner", "off", timeout=timeout)
            enabled = False
            applied_profile = "off"
        else:
            result = await self._runner(
                "set",
                uuid,
                "--network-conditioner",
                "on",
                "--network-conditioner-profile",
                norm,
                timeout=timeout,
            )
            enabled = True
            applied_profile = norm

        if not result.ok:
            raise PrlCommandError(result)

        return NetworkConditionResult(
            vm=vm,
            uuid=uuid,
            enabled=enabled,
            profile=applied_profile,
            message=result.stdout.strip() or f"Set network conditioner to '{applied_profile}' for '{vm}'.",
        )

    async def optimize_windows(
        self,
        vm: str,
        exclusion_paths: list[str] | None = None,
        exclusion_processes: list[str] | None = None,
        *,
        timeout: float = 60.0,
    ) -> WindowsOptimizationResult:
        """Optimize Windows guest VM by setting Defender exclusions and execution policy."""
        uuid = await self._vms.resolve(vm)
        await status_for_guest_exec(self._vms, uuid)
        family = await self._vms.os_family(uuid)
        if family != "windows":
            try:
                label = (await self._vms.status(uuid)).name
            except Exception:
                label = vm
            raise RuntimeError(f"vm_optimize_windows only applies to Windows guests ({label} is {family}).")
        processes = exclusion_processes or ["node.exe", "npm.cmd", "pnpm.cmd", "git.exe", "python.exe"]
        # Commands run as SYSTEM, whose $env:TEMP is C:\Windows\Temp; by default also
        # exclude every user profile's temp folder, where builds and installers work.
        paths_ps = "@(" + ", ".join(ps_quote(p) for p in (exclusion_paths or [r"C:\Windows\Temp"])) + ")"
        user_temps = (
            "" if exclusion_paths else
            "$paths += @(Get-ChildItem -LiteralPath 'C:\\Users' -Directory -ErrorAction SilentlyContinue | "
            "ForEach-Object { Join-Path $_.FullName 'AppData\\Local\\Temp' } | Where-Object { Test-Path -LiteralPath $_ }); "
        )
        script = (
            f"$paths = {paths_ps}; {user_temps}"
            f"$procs = @({', '.join(ps_quote(p) for p in processes)}); "
            "Add-MpPreference -ExclusionPath $paths -ErrorAction SilentlyContinue; "
            "Add-MpPreference -ExclusionProcess $procs -ErrorAction SilentlyContinue; "
            "Set-ExecutionPolicy -Scope LocalMachine -ExecutionPolicy Bypass -Force -ErrorAction SilentlyContinue; "
            "$now = Get-MpPreference -ErrorAction SilentlyContinue; "
            "@{ paths = @($paths | Where-Object { $now.ExclusionPath -contains $_ }); "
            "procs = @($procs | Where-Object { $now.ExclusionProcess -contains $_ }); "
            # -Scope LocalMachine: this session itself runs with -ExecutionPolicy Bypass.
            "policy = [string](Get-ExecutionPolicy -Scope LocalMachine) } | ConvertTo-Json -Compress"
        )

        result = await self._runner(
            "exec",
            uuid,
            "powershell.exe",
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-Command",
            script,
            timeout=timeout,
        )
        if not result.ok:
            raise PrlCommandError(result)

        try:
            report = json.loads(result.stdout.strip().splitlines()[-1])
            paths = [str(x) for x in (report.get("paths") or [])]
            added = [str(x) for x in (report.get("procs") or [])]
            exec_policy = str(report.get("policy") or "unknown")
        except (ValueError, IndexError, AttributeError):
            raise RuntimeError(f"Unexpected output from the Windows guest: {result.stdout[-300:]!r}") from None
        note = ""
        if not paths and not added:
            note = " No Defender exclusions are in place: Defender may be off, managed by policy, or Tamper Protection blocked the change."

        return WindowsOptimizationResult(
            vm=vm,
            uuid=uuid,
            defender_exclusions_added=paths,
            process_exclusions_added=added,
            execution_policy=exec_policy,
            message=f"Windows VM '{vm}': {len(paths)} folder and {len(added)} process exclusion(s) in place; "
            f"execution policy {exec_policy}.{note}",
        )


class ConfigureResult(BaseModel):
    """Result of changing VM settings."""

    model_config = ConfigDict(extra="forbid")

    vm: str
    uuid: str
    changed: list[str]
    message: str


class PortForward(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    protocol: str
    host_port: int
    vm_port: int
    destination: str


TOOLS_ISOS = {
    ("linux", True): "prl-tools-lin-arm.iso",
    ("linux", False): "prl-tools-lin.iso",
    ("windows", True): "prl-tools-win-arm.iso",
    ("windows", False): "prl-tools-win.iso",
    ("macos", True): "prl-tools-mac-arm.iso",
    ("macos", False): "prl-tools-mac.iso",
}


def tools_iso_path(family: str, arm: bool) -> Path | None:
    import os
    import shutil as _shutil

    name = TOOLS_ISOS.get((family, arm))
    if not name:
        return None
    candidates = []
    prlctl = _shutil.which("prlctl")
    if prlctl:
        candidates.append(Path(os.path.realpath(prlctl)).parent.parent / "Resources" / "Tools" / name)
    candidates.append(Path("/Applications/Parallels Desktop.app/Contents/Resources/Tools") / name)
    return next((c for c in candidates if c.is_file()), None)


async def _ok(runner: Runner, *args: str, timeout: float = 60.0) -> CommandResult:
    result = await runner(*args, timeout=timeout)
    if not result.ok:
        raise PrlCommandError(result)
    return result


async def configure_vm(
    vms: VmService,
    vm: str,
    *,
    runner: Runner = run_prlctl,
    name: str | None = None,
    description: str | None = None,
    cpus: int | None = None,
    memory_mb: int | None = None,
    network: str | None = None,
    shared_clipboard: str | None = None,
    isolate: bool | None = None,
    startup_view: str | None = None,
    autostart: str | None = None,
) -> ConfigureResult:
    """Change VM settings; CPU and memory need the VM shut down, the rest apply live."""

    uuid = await vms.resolve(vm)
    changed: list[str] = []
    if cpus is not None or memory_mb is not None:
        state = (await vms.status(uuid)).status.lower()
        if state not in {"stopped"}:
            raise RuntimeError(f"Changing CPUs or memory needs the VM shut down (it is {state}). Stop it first.")
    if name is not None:
        if not name.strip():
            raise ValueError("name must not be empty")
        await _ok(runner, "set", uuid, "--name", name.strip())
        changed.append(f"name={name.strip()}")
    if description is not None:
        # prlctl 27 treats an empty --description value as "not set" and still
        # exits 0, so the old text stays. A single space is stored as blank.
        await _ok(runner, "set", uuid, "--description", description if description else " ")
        changed.append("description")
    if cpus is not None:
        if cpus < 1 or cpus > 64:
            raise ValueError("cpus must be between 1 and 64")
        await _ok(runner, "set", uuid, "--cpus", str(cpus))
        changed.append(f"cpus={cpus}")
    if memory_mb is not None:
        if memory_mb < 512:
            raise ValueError("memory_mb must be at least 512")
        await _ok(runner, "set", uuid, "--memsize", str(memory_mb))
        changed.append(f"memory_mb={memory_mb}")
    if network is not None:
        kind = network.strip().lower().replace("_", "-")
        if kind not in {"shared", "bridged", "host-only", "hostonly"}:
            raise ValueError("network must be shared, bridged or host-only")
        kind = "host-only" if kind == "hostonly" else kind
        await _ok(runner, "set", uuid, "--device-set", "net0", "--type", kind)
        changed.append(f"network={kind}")
    if shared_clipboard is not None:
        mode = shared_clipboard.strip().lower()
        if mode not in {"on", "off", "host-to-guest", "guest-to-host"}:
            raise ValueError("shared_clipboard must be on, off, host-to-guest or guest-to-host")
        await _ok(runner, "set", uuid, "--shared-clipboard", mode)
        changed.append(f"shared_clipboard={mode}")
    if isolate is not None:
        await _ok(runner, "set", uuid, "--isolate-vm", "on" if isolate else "off")
        changed.append(f"isolate={'on' if isolate else 'off'}")
    if startup_view is not None:
        view = startup_view.strip().lower()
        if view not in {"same", "window", "coherence", "fullscreen", "modality", "headless"}:
            raise ValueError("startup_view must be same, window, coherence, fullscreen, modality or headless")
        await _ok(runner, "set", uuid, "--startup-view", view)
        changed.append(f"startup_view={view}")
    if autostart is not None:
        mode = autostart.strip().lower()
        if mode not in {"off", "open-window", "start-app", "start-host", "user-login"}:
            raise ValueError("autostart must be off, open-window, start-app, start-host or user-login")
        await _ok(runner, "set", uuid, "--autostart", mode)
        changed.append(f"autostart={mode}")
    if not changed:
        raise ValueError("Nothing to change: pass at least one setting.")
    message = "Updated " + ", ".join(changed)
    if isolate:
        from .guest import ISOLATE_ON_NOTE

        message = f"{message}. {ISOLATE_ON_NOTE}"
    return ConfigureResult(vm=vm, uuid=uuid, changed=changed, message=message)


async def list_port_forwards(srv_runner: Runner | None = None) -> list[PortForward]:
    from .prl import run_argv

    result = await (srv_runner or (lambda *a, timeout: run_argv("prlsrvctl", *a, timeout=timeout)))(
        "net", "info", "Shared", "-j", timeout=30.0
    )
    if not result.ok:
        raise PrlCommandError(result)
    import json as _json

    data = _json.loads(result.stdout or "{}")
    nat = data.get("NAT server") or {}
    rules: list[PortForward] = []
    for protocol_key, protocol in (("TCP rules", "tcp"), ("UDP rules", "udp")):
        for rule_name, rule in (nat.get(protocol_key) or {}).items():
            rules.append(
                PortForward(
                    name=rule_name,
                    protocol=protocol,
                    host_port=int(rule.get("source port", 0)),
                    vm_port=int(rule.get("destination port", 0)),
                    destination=str(rule.get("destination IP/VM id", "")).strip("{}").lower(),
                )
            )
    return rules


async def add_port_forward(vms: VmService, vm: str, host_port: int, vm_port: int, *, protocol: str = "tcp", name: str | None = None) -> PortForward:
    from .prl import run_argv

    uuid = await vms.resolve(vm)
    protocol = protocol.lower()
    if protocol not in {"tcp", "udp"}:
        raise ValueError("protocol must be tcp or udp")
    for port in (host_port, vm_port):
        if not 1 <= int(port) <= 65535:
            raise ValueError("ports must be between 1 and 65535")
    rule = name or f"pmcp-{uuid[:8]}-{protocol}-{host_port}"
    if not all(c.isalnum() or c in "-_." for c in rule):
        raise ValueError("rule name may only contain letters, digits, '-', '_' and '.'")
    result = await run_argv(
        "prlsrvctl", "net", "set", "Shared", f"--nat-{protocol}-add", f"{rule},{int(host_port)},{uuid},{int(vm_port)}", timeout=30.0
    )
    if not result.ok:
        raise PrlCommandError(result)
    return PortForward(name=rule, protocol=protocol, host_port=int(host_port), vm_port=int(vm_port), destination=uuid)


async def remove_port_forward(name: str, *, protocol: str = "tcp") -> str:
    from .prl import run_argv

    result = await run_argv("prlsrvctl", "net", "set", "Shared", f"--nat-{protocol.lower()}-del", name, timeout=30.0)
    if not result.ok:
        raise PrlCommandError(result)
    return f"Removed port forward {name}"


async def move_vm_to_trash(vms: VmService, vm: str, *, runner: Runner = run_prlctl) -> DeleteResult:
    """Unregister a stopped VM and move its bundle to the Trash (recoverable)."""

    import shutil as _shutil

    uuid = await vms.resolve(vm)
    status = await vms.status(uuid)
    if status.status.lower() not in {"stopped", "suspended"}:
        raise RuntimeError(f"Shut the VM down before deleting it (it is {status.status}).")
    if not status.home_path:
        raise RuntimeError("Parallels did not report where this VM is stored.")
    bundle = Path(status.home_path.rstrip("/"))
    if bundle.name == "config.pvs":
        bundle = bundle.parent
    if not bundle.exists():
        raise RuntimeError(f"VM bundle not found at {bundle}")
    await _ok(runner, "unregister", uuid)
    trash = Path.home() / ".Trash"
    trash.mkdir(exist_ok=True)
    target = trash / bundle.name
    counter = 2
    while target.exists():
        target = trash / f"{bundle.stem} {counter}{bundle.suffix}"
        counter += 1
    _shutil.move(str(bundle), str(target))
    try:
        from .cleanup import purge
        await purge(uuid)
    except Exception:
        pass
    return DeleteResult(vm=vm, uuid=uuid, deleted=True, message=f"Moved '{status.name}' to the Trash ({target}). Drag it out and double-click it to restore.")
