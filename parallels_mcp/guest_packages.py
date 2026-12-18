"""What to tell an agent when a Linux guest is missing a helper package.

VMBridge never installs guest packages on its own. When a sign-in password is
stored for the VM, the hint names the vm_run call that would install it, so the
agent (or the user) can decide.
"""

from __future__ import annotations

from . import secrets


def install_hint(package: str) -> str:
    return f"install {package} in the guest: sudo apt install {package}"


async def install_offer(uuid: str, package: str, hint: str | None = None) -> str:
    """The install hint, plus how to install it from here when a password is stored."""

    hint = (hint or install_hint(package)).rstrip(". ")
    try:
        stored = await secrets.has_password(uuid)
    except Exception:
        stored = False
    if stored:
        return (
            f"{hint}. A sign-in password is stored for this VM, so you can install it with "
            f"vm_run sudo=true command=\"apt-get install -y {package}\" (VMBridge does not install it on its own)."
        )
    return (
        f"{hint}. To install it from here, save the guest password with vm_set_signin_password, "
        f"then run vm_run sudo=true command=\"apt-get install -y {package}\"."
    )
