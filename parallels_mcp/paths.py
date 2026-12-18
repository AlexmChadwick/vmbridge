"""Where this package keeps its state on the host."""

from __future__ import annotations

import os
from pathlib import Path
import stat

from .brand import first_env

APP_NAME = "VMBridge"
# On-disk name of the folder this product used before it was called VMBridge.
# The app and the daemon rename it; user-facing copy does not.
LEGACY_APP_NAME = "Parallels Pro MCP"


def state_dir() -> Path:
    """Shared state for the MCP servers, CLI, daemon and the native app.

    ``VMBRIDGE_HOME`` overrides it, then ``PARALLELS_MCP_HOME`` (tests use that
    to stay out of the real folder). With neither set, the folder is
    ``~/Library/Application Support/VMBridge``. A previous folder is renamed
    onto that path on first use, preserving its contents. If
    the rename fails, the previous folder is still read and written.
    """

    override = first_env("VMBRIDGE_HOME", "PARALLELS_MCP_HOME")
    if override:
        path = Path(override).expanduser()
    else:
        base = Path.home() / "Library" / "Application Support"
        path = claim_state_dir(base / APP_NAME, base / LEGACY_APP_NAME)
    _private_dir(path)
    return path


def claim_state_dir(modern: Path, legacy: Path) -> Path:
    """Return ``modern``, moving ``legacy`` onto it when that is safe.

    If both folders exist, use ``modern`` without merging their contents.
    """

    for _ in range(2):
        if _is_dir(legacy) and not modern.exists():
            try:
                modern.parent.mkdir(parents=True, exist_ok=True)
                os.rename(legacy, modern)
                return modern
            except FileNotFoundError:
                # The other process (app or daemon) renamed it first.
                continue
            except OSError:
                if _is_dir(modern):
                    break
                if _is_dir(legacy):
                    return legacy
                continue
        break
    if _is_dir(modern):
        return modern
    if _is_dir(legacy):
        return legacy
    return modern


def _is_dir(path: Path) -> bool:
    try:
        return path.is_dir()
    except OSError:
        return False


def config_path() -> Path:
    return state_dir() / "config.json"


def audit_path() -> Path:
    return state_dir() / "activity.jsonl"


def daemon_info_path() -> Path:
    return state_dir() / "daemon.json"


def notes_dir() -> Path:
    path = state_dir() / "notes"
    _private_dir(path)
    return path


def jobs_dir() -> Path:
    path = state_dir() / "jobs"
    _private_dir(path)
    return path


def outbox_dir(*, create: bool = True) -> Path:
    """Files agents hand to the user land here ("send files to the Mac").

    ``create=False`` only returns the path. A missing guest file must not
    create ``~/Downloads/From VMs``.
    """

    override = first_env("VMBRIDGE_OUTBOX", "PARALLELS_MCP_OUTBOX")
    path = Path(override).expanduser() if override else Path.home() / "Downloads" / "From VMs"
    if create:
        path.mkdir(parents=True, exist_ok=True)
    return path


def _private_dir(path: Path) -> None:
    """Create ``path`` as mode 0700, and tighten it if it already exists looser.

    ``mkdir(..., mode=0o700)`` does not change a directory that is already
    there. The app used to create the state folder as 0755.
    """

    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        current = stat.S_IMODE(path.stat().st_mode)
    except OSError:
        return
    if current & 0o077:
        try:
            os.chmod(path, 0o700)
        except OSError:
            pass


def write_private(path: Path, data: str) -> None:
    """Atomically replace ``path`` with ``data``, readable only by this user.

    The temporary name is unlinked first and opened with ``O_EXCL`` and
    ``O_NOFOLLOW``, so a symlink planted there is not followed into another file.
    """

    _private_dir(path.parent)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        os.unlink(tmp)
    except FileNotFoundError:
        pass
    fd = os.open(tmp, flags, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
