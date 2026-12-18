"""Give AI agents a Parallels Desktop VM as their own computer, over MCP."""

from __future__ import annotations

import os
import sys
from pathlib import Path

# A signed app must not grow new bytecode. -B on the launchers sets this before
# import; this line covers a client that runs `python -m parallels_mcp` itself.
sys.dont_write_bytecode = True

__all__ = ["__version__", "commit_id", "version_label"]

__version__ = "1.1.0"
_CACHED_COMMIT: str | None | bool = False


def _read_git_head(git: Path) -> str | None:
    """The current commit from a ``.git`` directory or ``gitdir:`` file. No subprocess."""

    try:
        if git.is_file():
            pointer = git.read_text(encoding="utf-8").strip()
            if not pointer.startswith("gitdir:"):
                return None
            git = Path(pointer.split(":", 1)[1].strip())
        head = (git / "HEAD").read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if head.startswith("ref:"):
        ref = head.split(" ", 1)[1].strip()
        try:
            head = (git / ref).read_text(encoding="utf-8").strip()
        except OSError:
            try:
                packed = (git / "packed-refs").read_text(encoding="utf-8")
            except OSError:
                return None
            head = ""
            for line in packed.splitlines():
                if not line or line.startswith("#") or line.startswith("^"):
                    continue
                sha, _, name = line.partition(" ")
                if name.strip() == ref:
                    head = sha.strip()
                    break
    if len(head) >= 7 and all(c in "0123456789abcdefABCDEF" for c in head[:12]):
        return head[:12]
    return None


def commit_id() -> str | None:
    """Short git commit for this build, or None when it cannot be known.

    ``VMBRIDGE_COMMIT`` wins. A packaged app stamps ``parallels_mcp/COMMIT`` at
    build time. A checkout reads ``.git`` directly, without running git.
    """

    global _CACHED_COMMIT
    if _CACHED_COMMIT is not False:
        return _CACHED_COMMIT  # type: ignore[return-value]
    forced = os.environ.get("VMBRIDGE_COMMIT", "").strip()
    found = forced.split()[0][:40] if forced else ""
    if not found:
        stamped = Path(__file__).resolve().parent / "COMMIT"
        try:
            text = stamped.read_text(encoding="utf-8").strip().split()[0]
        except OSError:
            text = ""
        if text and text.lower() != "unknown":
            found = text[:40]
    if not found:
        here = Path(__file__).resolve().parent
        for parent in (here, *here.parents):
            git = parent / ".git"
            if git.exists():
                found = _read_git_head(git) or ""
                break
    _CACHED_COMMIT = found or None
    return _CACHED_COMMIT


def version_label() -> str:
    """``1.1.0`` or ``1.1.0 (abc123)`` when the commit is known."""

    commit = commit_id()
    if commit:
        return f"{__version__} ({commit})"
    return __version__
