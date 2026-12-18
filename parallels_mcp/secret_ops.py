"""Server-side secret input and sudo execution."""
from __future__ import annotations

import asyncio
import shlex

from . import secrets
from .credentials import redact
from .guest import shell_argv
from .keys import untypeable_chars


async def type_secret(computer, uuid: str, *, kind: str = "signin", vms=None) -> None:
    if kind not in {"signin", "sudo"}:
        raise ValueError("kind must be 'signin' or 'sudo'.")
    stored = await secrets.get_password(uuid)
    if stored is None:
        raise ValueError("No password is stored for this VM. Use vm_set_signin_password first.")
    if kind == "sudo" and vms is not None:
        # The stored password belongs to the guest account. On Windows that is not a sudo
        # password, and typing it into a UAC or other prompt is not what the caller meant.
        family = await vms.os_family(uuid)
        if family not in {"linux", "macos"}:
            raise ValueError("kind='sudo' is available only for Linux and macOS guests.")
    if untypeable_chars(stored[1]):
        raise ValueError("The stored password cannot be typed using the guest keyboard layout.")
    try:
        await computer.type_keys(uuid, stored[1], delay_ms=18)
    except Exception:
        raise RuntimeError("Could not type the stored password. Check the VM keyboard connection.") from None


async def run_sudo(guest, uuid: str, command: str, *, cwd=None, env=None, shell="auto", timeout=50.0) -> dict:
    # A stopped or paused VM: say so (and which tool starts it) instead of a vague sudo failure.
    require = getattr(guest, "_require_commandable", None)
    if require is not None:
        await require(uuid)
    stored = await secrets.get_password(uuid)
    if stored is None:
        raise ValueError("No password is stored for sudo. Use vm_set_signin_password first.")
    family = await guest.vms.os_family(uuid)
    if family not in {"linux", "macos"}:
        raise ValueError("sudo is available only for Linux and macOS guests.")
    user, password = stored
    script = shell_argv(command, family=family, shell=shell, cwd=cwd, env=env)
    # stdin is separate from argv. sudo consumes the credential before the program
    # starts; the command receives EOF. No secret enters a job file or shell text.
    argv = ["sudo", "-k", "-S", "-p", "[VMBridge sudo]", "--", *script]
    try:
        result = await asyncio.wait_for(guest.execute(uuid, argv, user=user, timeout=max(5, min(timeout, 50)),
                                                     stdin=password + "\n", retries=0), timeout=max(5, min(timeout, 50)) + 1)
    except Exception:
        raise RuntimeError("The sudo command did not complete. Check guest connectivity and the stored credential.") from None
    output = redact(result.stdout).replace("[VMBridge sudo]", "")
    error = redact(result.stderr).replace("[VMBridge sudo]", "")
    return {"ok": result.ok, "returncode": result.returncode, "stdout": output, "stderr": error,
            "stdout_truncated": result.stdout_truncated, "stderr_truncated": result.stderr_truncated,
            "ran_as": "root", "background": False}
