"""Eject optical media in the guest before changing host optical devices."""
from __future__ import annotations

from .prl import PrlCommandError, run_prlctl

LINUX_EJECT = 'for d in /dev/sr[0-9]*; do [ -b "$d" ] && (eject "$d" 2>/dev/null || umount "$d" 2>/dev/null || true); done'
WINDOWS_EJECT = (
    "$s = New-Object -ComObject Shell.Application; "
    "Get-CimInstance Win32_CDROMDrive | ForEach-Object { "
    "$drive = $_.Drive; if ($drive) { $s.Namespace(17).ParseName($drive).InvokeVerb('Eject') } }"
)
MACOS_EJECT = "drutil eject 2>/dev/null || true"


async def eject_guest(guest, uuid: str, *, family: str | None = None) -> bool:
    """Return False if exec is unavailable. Attempts in-guest eject to avoid Parallels modals."""
    try:
        family = family or await guest.vms.os_family(uuid)
    except Exception:
        family = "linux"
    script = WINDOWS_EJECT if family == "windows" else MACOS_EJECT if family == "macos" else LINUX_EJECT
    try:
        result = await guest.run_shell(uuid, script, admin=True, timeout=4, retries=0)
        return bool(result.ok)
    except Exception:
        return False


async def disconnect(guest, uuid: str, device: str = "cdrom0", *, runner=run_prlctl, remove: bool = False) -> None:
    try:
        state = await guest.vms.status(uuid)
        if state.status.lower() == "running":
            await eject_guest(guest, uuid)
    except Exception:
        pass

    result = await runner("set", uuid, "--device-disconnect", device, timeout=15)
    if remove:
        del_result = await runner("set", uuid, "--device-del", device, timeout=15)
        if not del_result.ok and not result.ok:
            raise PrlCommandError(del_result)
