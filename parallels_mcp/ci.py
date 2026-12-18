"""Run a command in a throwaway copy of a VM (ephemeral VM run).

Linked-clones a shut-down base VM, boots the clone headless, copies inputs in,
runs the command, copies results out, then deletes the clone. The base VM is
never modified, so every run starts from the same clean state.
"""

from __future__ import annotations

from datetime import datetime
import time
from typing import Any

from pydantic import BaseModel, ConfigDict

from .services import Services


class EphemeralResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    base_vm: str
    clone: str
    kept: bool
    returncode: int | None
    ok: bool
    stdout: str
    stderr: str
    copied_in: list[str]
    copied_out: list[str]
    duration_s: float
    log: list[str]


async def run_ephemeral(
    services: Services,
    base_vm: str,
    command: str,
    *,
    copy_in: list[dict[str, str]] | None = None,
    copy_out: list[dict[str, str]] | None = None,
    admin: bool = False,
    timeout_s: float = 1800.0,
    keep: bool = False,
    boot_timeout_s: float = 300.0,
) -> EphemeralResult:
    started = time.monotonic()
    log: list[str] = []
    base_uuid = await services.vms.resolve(base_vm)
    base = await services.vms.status(base_uuid)
    if base.status.lower() != "stopped":
        raise RuntimeError(f"Shut down {base.name} first: linked clones need the base VM stopped (it is {base.status}).")
    clone_name = f"{base.name} (run {datetime.now().strftime('%Y%m%d-%H%M%S')})"
    await services.manage.clone(base_uuid, clone_name, linked=True)
    log.append(f"cloned {base.name} -> {clone_name}")
    clone_uuid = await services.vms.resolve(clone_name)
    copied_in: list[str] = []
    copied_out: list[str] = []
    result = None
    try:
        await services.manage.set_headless(clone_uuid, enabled=True)
        await services.lifecycle.start(clone_uuid)
        log.append("started headless")
        await services.lifecycle.wait_ready(clone_uuid, timeout=boot_timeout_s)
        log.append("guest ready")
        for item in copy_in or []:
            await services.transfer.copy_to_guest(clone_uuid, item["host"], item["guest"], admin=admin)
            copied_in.append(f"{item['host']} -> {item['guest']}")
        result = await services.guest.run_shell(clone_uuid, command, admin=admin, timeout=timeout_s, output_limit=20_000)
        log.append(f"command exited {result.returncode}")
        for item in copy_out or []:
            try:
                await services.transfer.copy_from_guest(clone_uuid, item["guest"], item["host"], admin=admin)
                copied_out.append(f"{item['guest']} -> {item['host']}")
            except Exception as exc:
                log.append(f"copy-out of {item['guest']} failed: {exc}")
    finally:
        if not keep:
            try:
                await services.lifecycle.stop(clone_uuid, force=True)
            except Exception:
                pass
            try:
                await services.native.call("forget", uuid=clone_uuid)
            except Exception:
                pass
            for _ in range(10):
                try:
                    await services.manage.delete(clone_uuid, confirm=True)
                    log.append("deleted the clone")
                    break
                except Exception:
                    import asyncio

                    await asyncio.sleep(2)
            else:
                log.append(f"could not delete {clone_name}; delete it by hand")
    return EphemeralResult(
        base_vm=base.name,
        clone=clone_name,
        kept=keep,
        returncode=result.returncode if result else None,
        ok=bool(result and result.ok),
        stdout=result.stdout if result else "",
        stderr=result.stderr if result else "",
        copied_in=copied_in,
        copied_out=copied_out,
        duration_s=round(time.monotonic() - started, 1),
        log=log,
    )


def describe(result: EphemeralResult) -> dict[str, Any]:
    return result.model_dump()
