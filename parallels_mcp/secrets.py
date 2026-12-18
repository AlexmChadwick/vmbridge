"""Guest sign-in passwords, kept in a private file.

VMBridge remembers each VM's password and types it at the login screen itself, so
the agent never sees it: the password is written to a mode-0600 file
in the state directory and is only ever read back to be typed into the guest.
It never appears in tool results, logs, or process arguments.

The login Keychain is not used. ``security find-generic-password`` prompts
("wants to access your keychain") when this process is not on the item's
access list, and there is no flag that turns that dialog off. A password that
was saved only in the Keychain before this change is not imported; saving it
again writes the file. ``PARALLELS_MCP_KEYCHAIN`` is ignored.
"""

from __future__ import annotations

import json

from .credentials import remember

from .paths import state_dir, write_private


class KeychainError(RuntimeError):
    """Saving or reading a sign-in password failed."""


def _path():
    return state_dir() / "signin-passwords.json"


def _normalize(uuid: str) -> str:
    return uuid.strip().strip("{}").lower()


def _load() -> dict[str, dict[str, str]]:
    try:
        data = json.loads(_path().read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(data, dict):
        return {}
    stored: dict[str, dict[str, str]] = {}
    for key, value in data.items():
        if not isinstance(value, dict):
            continue
        user = value.get("user")
        password = value.get("password")
        if isinstance(user, str) and isinstance(password, str):
            stored[_normalize(str(key))] = {"user": user, "password": password}
    return stored


def _save(stored: dict[str, dict[str, str]]) -> None:
    try:
        write_private(_path(), json.dumps(stored, indent=2, sort_keys=True) + "\n")
    except OSError as exc:
        raise KeychainError(f"Could not save the sign-in password: {exc}") from exc


def _require_single_line(value: str, label: str) -> None:
    if "\n" in value or "\r" in value:
        raise ValueError(f"{label} cannot contain line breaks")


async def set_password(uuid: str, user: str, password: str) -> None:
    if not user or not password:
        raise ValueError("both a user name and a password are required")
    _require_single_line(user, "user names")
    _require_single_line(password, "passwords")
    remember(password)
    stored = _load()
    stored[_normalize(uuid)] = {"user": user, "password": password}
    _save(stored)


async def get_password(uuid: str) -> tuple[str, str] | None:
    """(user, password) for a VM, or None when nothing is stored."""

    entry = _load().get(_normalize(uuid))
    if entry is None:
        return None
    remember(entry["password"])
    return entry["user"], entry["password"]


async def has_password(uuid: str) -> bool:
    return _normalize(uuid) in _load()


async def delete_password(uuid: str) -> bool:
    """Remove the stored credential for the VM. False when there was none."""

    stored = _load()
    key = _normalize(uuid)
    if key not in stored:
        return False
    del stored[key]
    _save(stored)
    return True
