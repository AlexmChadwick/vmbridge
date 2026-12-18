"""Keep the unit suite from starting prlctl or prlsrvctl.

``scripts/run-tests.sh`` loads this module from sitecustomize before any test
imports the application. Importing this file must not import ``parallels_mcp``.
"""

from __future__ import annotations

import importlib.util
import os
import sys
from typing import Any

_BLOCKED = {"prlctl", "prlsrvctl"}
_HOOK_INSTALLED = False
_FINDER_INSTALLED = False


def live_host_requested() -> bool:
    """True when host doctor checks should talk to a real Parallels install."""

    return os.environ.get("VMB_LIVE_HOST", "").strip().lower() in {"1", "true", "yes"}


def _basename(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        text = os.fsdecode(value)
    else:
        text = str(value)
    return os.path.basename(text)


def _argv0(argv: object) -> str:
    if isinstance(argv, (list, tuple)) and argv:
        return _basename(argv[0])
    if isinstance(argv, (str, bytes)):
        return _basename(argv)
    return ""


def spawned_name(event: str, args: tuple[Any, ...]) -> str | None:
    """Basename of a spawned prlctl or prlsrvctl, or None for any other program."""

    candidates: list[str] = []
    if event == "subprocess.Popen" and args:
        candidates.append(_basename(args[0]))
        if len(args) > 1:
            candidates.append(_argv0(args[1]))
    elif event == "os.spawn" and len(args) > 1:
        candidates.append(_basename(args[1]))
        if len(args) > 2:
            candidates.append(_argv0(args[2]))
    elif event in {"os.exec", "os.posix_spawn"} and args:
        candidates.append(_basename(args[0]))
        if len(args) > 1:
            candidates.append(_argv0(args[1]))
    else:
        return None
    for name in candidates:
        if name in _BLOCKED:
            return name
    return None


def _env_of(event: str, args: tuple[Any, ...]) -> object:
    if event in {"subprocess.Popen", "os.spawn"}:
        return args[3] if len(args) > 3 else None
    if event in {"os.exec", "os.posix_spawn"}:
        return args[2] if len(args) > 2 else None
    return None


def _expects_refusal(env: object) -> bool:
    if not isinstance(env, dict):
        return False
    value = env.get("VMB_PRL_GUARD_EXPECT", env.get(b"VMB_PRL_GUARD_EXPECT"))
    if isinstance(value, bytes):
        return value == b"1"
    return value == "1"


def _argv_text(event: str, args: tuple[Any, ...]) -> str:
    argv: object = None
    if event == "subprocess.Popen" and len(args) > 1:
        argv = args[1]
    elif event == "os.spawn" and len(args) > 2:
        argv = args[2]
    elif event in {"os.exec", "os.posix_spawn"} and len(args) > 1:
        argv = args[1]
    if not isinstance(argv, (list, tuple)):
        return spawned_name(event, args) or ""
    parts: list[str] = []
    for item in list(argv)[:8]:
        parts.append(os.fsdecode(item) if isinstance(item, bytes) else str(item))
    return " ".join(parts)


def _record(line: str) -> None:
    path = os.environ.get("VMB_PRL_AUDIT_LOG", "")
    if not path:
        return
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(line if line.endswith("\n") else line + "\n")


def audit_hook(event: str, args: tuple[Any, ...]) -> None:
    """Fail the caller when a Parallels host command is about to start."""

    payload = args if isinstance(args, tuple) else tuple(args)
    name = spawned_name(event, payload)
    if name is None:
        return
    if not _expects_refusal(_env_of(event, payload)):
        _record(f"audit {event}: {_argv_text(event, payload)}")
    raise RuntimeError(f"unit tests must not spawn {name} ({event})")


def install_audit_hook() -> None:
    global _HOOK_INSTALLED
    if _HOOK_INSTALLED:
        return
    sys.addaudithook(audit_hook)
    _HOOK_INSTALLED = True


class RefusingVmService:
    """Inventory stand-in. It never constructs a client that runs prlctl."""

    async def list_vms(self, *_args: object, **_kwargs: object) -> None:
        raise AssertionError("unit tests must not call prlctl or prlsrvctl or read host VM inventory")

    inventory = list_vms
    resolve = list_vms
    status = list_vms
    os_family = list_vms
    is_windows = list_vms

    def __getattr__(self, name: str) -> object:
        raise AssertionError(f"unit tests must not call prlctl or prlsrvctl or read host VM inventory ({name})")


def _seed(service: Any) -> None:
    current = service.__dict__.get("vms")
    if not isinstance(current, RefusingVmService):
        service.__dict__["vms"] = RefusingVmService()


def patch_services_module(services: Any) -> None:
    """Point the process-wide services at ``RefusingVmService``.

    Safe to call more than once. A real ``VmService`` already cached on the
    singleton is replaced.
    """

    if getattr(services, "_vmb_guard", False):
        if services._services is not None:
            _seed(services._services)
        return
    services._vmb_real_new_vm_service = services.new_vm_service

    def refusing_factory() -> RefusingVmService:
        return RefusingVmService()

    services.new_vm_service = refusing_factory
    real_get = services.get_services

    def guarded() -> Any:
        service = real_get()
        _seed(service)
        return service

    guarded._vmb_guard = True  # type: ignore[attr-defined]
    services.get_services = guarded
    services._vmb_guard = True
    if services._services is not None:
        _seed(services._services)


class _PatchingLoader:
    def __init__(self, inner: Any) -> None:
        self._inner = inner

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    def exec_module(self, module: Any) -> None:
        self._inner.exec_module(module)
        patch_services_module(module)


class _ServicesFinder:
    """Patch ``parallels_mcp.services`` the first time it is imported."""

    def find_spec(self, fullname: str, path: Any = None, target: Any = None) -> Any:
        if fullname != "parallels_mcp.services":
            return None
        try:
            sys.meta_path.remove(self)
        except ValueError:
            pass
        spec = importlib.util.find_spec(fullname)
        if spec is None or spec.loader is None:
            return None
        spec.loader = _PatchingLoader(spec.loader)
        return spec


def watch_services_import() -> None:
    """Arrange for the next import of the services module to refuse host inventory."""

    global _FINDER_INSTALLED
    existing = sys.modules.get("parallels_mcp.services")
    if existing is not None:
        patch_services_module(existing)
        return
    if _FINDER_INSTALLED:
        return
    sys.meta_path.insert(0, _ServicesFinder())
    _FINDER_INSTALLED = True
