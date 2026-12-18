"""Bi-directional file and directory streaming between host and Parallels guests."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
import io
import os
from pathlib import Path
import posixpath
import secrets
import shutil
import stat
import tarfile
import tempfile
from typing import Any

from pydantic import BaseModel, ConfigDict

from .guest import GuestService, ps_quote, status_for_guest_exec
from .limits import HANDOFF_AFTER_S, background_copy_timeout, byte_count
from .prl import BinaryCommandResult, CommandResult, run_prlctl_binary
from .vm import VmService


BinaryRunner = Callable[..., Awaitable[BinaryCommandResult]]

# tarfile extraction filters came with Python 3.12 and were backported to later patch releases of 3.8-3.11, so some
# 3.10 builds have none. Always read through the module global at call time, so tests can patch it.
_HAS_FILTERS = hasattr(tarfile, "data_filter")


class FileTransferResult(BaseModel):
    """Result of copying files or directories between host and guest."""

    model_config = ConfigDict(extra="forbid")

    vm: str
    uuid: str
    source: str
    destination: str
    bytes: int
    message: str
    background: bool = False
    copy_id: str | None = None
    complete: bool = True
    bytes_done: int = 0
    bytes_total: int | None = None


def _tar_path(path: str) -> str:
    """A path from the guest's archive with Windows backslashes and a leading ``./`` taken out."""

    path = path.replace("\\", "/")
    return path[2:] if path.startswith("./") else path


def _unsafe_arcname(name: str) -> bool:
    """True when a tar member name would land outside the directory it is extracted into."""

    text = name.replace("\\", "/").strip()
    if not text or text in {".", ".."}:
        return True
    if text.startswith("/") or text.startswith("../"):
        return True
    if len(text) >= 2 and text[1] == ":":
        return True
    parts = [part for part in text.split("/") if part not in {"", "."}]
    return not parts or any(part == ".." for part in parts)


def _symlink_target_escapes(arcname: str, linkname: str) -> bool:
    """True when extracting this symlink would plant a target outside the archive root.

    The host-resolved path is not enough: a link whose stored target walks out
    and back into the source tree still extracts as that stored target, which
    can land outside the guest destination. A ``..`` after an ordinary
    component (``up/../x``) is refused outright: where it lands depends on
    ``up`` still being a directory when the link is followed, and ``up`` can be
    swapped for a symlink after this check. Leading ``..`` components only
    climb the link's own parents, which are directories in the archive.
    """

    text = linkname.replace("\\", "/").strip()
    if not text:
        return True
    if text.startswith("/") or text.startswith("//"):
        return True
    if len(text) >= 2 and text[1] == ":":
        return True
    seen_name = False
    for part in text.split("/"):
        if part in {"", "."}:
            continue
        if part != "..":
            seen_name = True
        elif seen_name:
            return True
    resolved = posixpath.normpath(
        posixpath.join(posixpath.dirname(arcname.replace("\\", "/")), text)
    )
    return resolved == ".." or resolved.startswith("../") or resolved.startswith("/")


def _before_tar_add(path: Path) -> None:
    """Called after the symlink scan and before the member is added.

    Tests replace this to swap a file for a symlink in that window.
    """

    return None


def _before_tar_content_open(path: Path) -> None:
    """Called after the scan and before this regular file is resolved and opened.

    Tests replace this to swap the file for an escaping symlink, or to swap a
    parent directory for a symlink, in that window. The open that follows does
    not use a path string: each component is opened with ``O_NOFOLLOW`` from
    the parent directory fd.
    """

    return None


_CHANGED_WHILE_COPYING = "changed while it was being copied"

# Reasons other than an escaping symlink. The result message keeps the symlink
# wording for names that do not end with one of these.
_COPY_TO_REASONS = (
    "fifo",
    "socket",
    "device",
    _CHANGED_WHILE_COPYING,
    "not a regular file",
)


@dataclass(frozen=True)
class _ScannedMember:
    """One member of a copy to the guest, as the scan saw it."""

    arcname: str
    parts: tuple[str, ...]
    dev: int
    ino: int
    mode: int
    path: Path


def _directory_flags() -> int:
    """``openat`` flags for a directory component. ``O_NOFOLLOW`` applies to that component."""

    flags = os.O_RDONLY | os.O_DIRECTORY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    return flags


def _regular_file_flags() -> int:
    """``openat`` flags for a regular file.

    ``O_NONBLOCK`` is so a FIFO planted in place of the file cannot block the
    open. The flag is cleared again before the bytes are read.
    """

    flags = os.O_RDONLY | os.O_NONBLOCK
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    return flags


def _special_kind(mode: int) -> str | None:
    """Why this inode must not be opened for reading, or None when it may be."""

    if stat.S_ISFIFO(mode):
        return "fifo"
    if stat.S_ISSOCK(mode):
        return "socket"
    if stat.S_ISCHR(mode) or stat.S_ISBLK(mode):
        return "device"
    return None


def _skip(skipped: list[str], arcname: str, reason: str | None = None) -> None:
    skipped.append(arcname if reason is None else f"{arcname} ({reason})")


def _same_inode(st: os.stat_result, member: _ScannedMember) -> bool:
    return (st.st_dev, st.st_ino) == (member.dev, member.ino)


def _component_is_relative(name: str) -> bool:
    """True when ``name`` is a single path component that cannot leave its parent fd."""

    return name not in {"", ".", ".."} and "/" not in name and "\\" not in name and "\x00" not in name


def _check_copy_to_source(src: Path) -> None:
    """Refuse a source that is not a regular file or folder, following a symlink to it.

    A FIFO named as the source would otherwise reach the directory open and
    fail with a raw ``NotADirectoryError``.
    """

    info = os.stat(src)
    if not (stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode)):
        kind = _special_kind(info.st_mode) or "special file"
        raise ValueError(f"Cannot copy {src} to the guest: it is a {kind}, not a regular file or folder.")


def _scan_copy_to_members(root: Path, archive_name: str | None, src: Path) -> list[_ScannedMember]:
    """Record each member's device and inode before anything is opened for the archive."""

    if archive_name is not None:
        info = os.lstat(src)
        return [_ScannedMember(archive_name, (src.name,), info.st_dev, info.st_ino, info.st_mode, src)]
    found: list[_ScannedMember] = []
    for entry in root.rglob("*"):
        arcname = entry.relative_to(root).as_posix()
        if _unsafe_arcname(arcname):
            raise ValueError(f"Refusing to archive {arcname!r}: it would land outside the guest folder")
        info = entry.lstat()
        found.append(
            _ScannedMember(
                arcname,
                tuple(entry.relative_to(root).parts),
                info.st_dev,
                info.st_ino,
                info.st_mode,
                entry,
            )
        )
    return found


def _open_parents(root_fd: int, parts: tuple[str, ...]) -> tuple[int, list[int]] | None:
    """Open each directory above the leaf from ``root_fd``.

    None means a component was not the directory the scan walked (it was
    replaced by a symlink, or it is gone). The caller closes the returned fds.
    ``root_fd`` itself is not in that list.
    """

    parent = root_fd
    opened: list[int] = []
    try:
        for name in parts[:-1]:
            if not _component_is_relative(name):
                raise ValueError(f"Refusing to archive a member with component {name!r}")
            fd = os.open(name, _directory_flags(), dir_fd=parent)
            opened.append(fd)
            parent = fd
    except OSError:
        for fd in opened:
            os.close(fd)
        return None
    except BaseException:
        for fd in opened:
            os.close(fd)
        raise
    return parent, opened


def _add_archive_member(
    archive: tarfile.TarFile,
    root: Path,
    root_fd: int,
    member: _ScannedMember,
    skipped: list[str],
) -> None:
    """Add ``member`` without following a symlink planted after the scan.

    Components are opened with ``openat`` and ``O_NOFOLLOW`` from ``root_fd``,
    never by path string. ``fstat`` of the opened leaf must be the device and
    inode the scan recorded. FIFOs, sockets and device nodes are listed in
    ``skipped`` and are not opened for reading.
    """

    _before_tar_add(member.path)
    if stat.S_ISREG(member.mode):
        _before_tar_content_open(member.path)
    if not member.parts or any(not _component_is_relative(part) for part in member.parts):
        raise ValueError(f"Refusing to archive {member.arcname!r}: it would land outside the guest folder")

    opened_parents = _open_parents(root_fd, member.parts)
    if opened_parents is None:
        _skip(skipped, member.arcname, _CHANGED_WHILE_COPYING)
        return
    parent_fd, opened = opened_parents
    try:
        leaf = member.parts[-1]
        try:
            info = os.lstat(leaf, dir_fd=parent_fd)
        except OSError:
            _skip(skipped, member.arcname, _CHANGED_WHILE_COPYING)
            return
        kind = _special_kind(info.st_mode)
        if kind is not None:
            _skip(skipped, member.arcname, kind)
            return
        if stat.S_ISLNK(info.st_mode):
            _add_symlink_at(archive, root, parent_fd, leaf, member, info, skipped)
            return
        if stat.S_ISDIR(info.st_mode):
            _add_directory_at(archive, parent_fd, leaf, member, skipped)
            return
        if not stat.S_ISREG(info.st_mode):
            _skip(skipped, member.arcname, "not a regular file")
            return
        _add_regular_at(archive, parent_fd, leaf, member, skipped)
    finally:
        for fd in opened:
            os.close(fd)


def _host_target_escapes(root: Path, parent: Path, raw: str) -> bool:
    """True when the link text resolves outside ``root`` on this machine."""

    try:
        target = (parent / raw).resolve()
        target.relative_to(root)
    except (OSError, ValueError):
        return True
    return False


def _add_symlink_at(
    archive: tarfile.TarFile,
    root: Path,
    parent_fd: int,
    leaf: str,
    member: _ScannedMember,
    info: os.stat_result,
    skipped: list[str],
) -> None:
    """Store a symlink from the directory fd, without opening its target.

    The link has to be the one the scan saw: a symlink then, and the same
    device and inode before and after the readlink. Anything else (a folder
    or file swapped for a link, or one link swapped for another) is skipped
    as changed.
    """

    if not stat.S_ISLNK(member.mode) or not _same_inode(info, member):
        _skip(skipped, member.arcname, _CHANGED_WHILE_COPYING)
        return
    try:
        raw = os.fsdecode(os.readlink(leaf, dir_fd=parent_fd))
        after = os.lstat(leaf, dir_fd=parent_fd)
    except OSError:
        _skip(skipped, member.arcname, _CHANGED_WHILE_COPYING)
        return
    if not stat.S_ISLNK(after.st_mode) or not _same_inode(after, member):
        _skip(skipped, member.arcname, _CHANGED_WHILE_COPYING)
        return
    parent = root.joinpath(*member.parts[:-1]) if len(member.parts) > 1 else root
    # The dir_fd readlink is what gets stored, so both checks read that text:
    # it must stay inside the archive as written, and resolve inside the
    # source tree on this machine.
    if _symlink_target_escapes(member.arcname, raw) or _host_target_escapes(root, parent, raw):
        _skip(skipped, member.arcname)
        return
    tar_member = tarfile.TarInfo(member.arcname)
    tar_member.type = tarfile.SYMTYPE
    tar_member.linkname = raw
    tar_member.mtime = int(info.st_mtime)
    tar_member.size = 0
    tar_member.uid = info.st_uid
    tar_member.gid = info.st_gid
    archive.addfile(tar_member)


def _add_directory_at(
    archive: tarfile.TarFile,
    parent_fd: int,
    leaf: str,
    member: _ScannedMember,
    skipped: list[str],
) -> None:
    fd: int | None = None
    try:
        try:
            fd = os.open(leaf, _directory_flags(), dir_fd=parent_fd)
            st = os.fstat(fd)
        except OSError:
            _skip(skipped, member.arcname, _CHANGED_WHILE_COPYING)
            return
        if not stat.S_ISDIR(st.st_mode) or not _same_inode(st, member):
            _skip(skipped, member.arcname, _CHANGED_WHILE_COPYING)
            return
        _add_dir_member(archive, st, member.arcname)
    finally:
        if fd is not None:
            os.close(fd)


def _add_regular_at(
    archive: tarfile.TarFile,
    parent_fd: int,
    leaf: str,
    member: _ScannedMember,
    skipped: list[str],
) -> None:
    fd: int | None = None
    try:
        try:
            fd = os.open(leaf, _regular_file_flags(), dir_fd=parent_fd)
            st = os.fstat(fd)
        except OSError:
            _skip(skipped, member.arcname, _CHANGED_WHILE_COPYING)
            return
        if not stat.S_ISREG(st.st_mode) or not _same_inode(st, member):
            _skip(skipped, member.arcname, _CHANGED_WHILE_COPYING)
            return
        # O_NONBLOCK let the open return if the inode was no longer a regular
        # file. The fd above is a regular file, so the read can block normally.
        os.set_blocking(fd, True)
        with os.fdopen(fd, "rb") as handle:
            fd = None
            tarinfo = archive.gettarinfo(arcname=member.arcname, fileobj=handle)
            if tarinfo is None:
                return
            tarinfo.name = member.arcname
            archive.addfile(tarinfo, handle)
    finally:
        if fd is not None:
            os.close(fd)


def _add_dir_member(archive: tarfile.TarFile, info: os.stat_result, arcname: str) -> None:
    member = tarfile.TarInfo(arcname)
    member.type = tarfile.DIRTYPE
    member.mode = stat.S_IMODE(info.st_mode)
    member.mtime = int(info.st_mtime)
    member.size = 0
    member.uid = info.st_uid
    member.gid = info.st_gid
    archive.addfile(member)


def _safe_file_mode(mode: int | None) -> int:
    """Guest file mode with setuid/setgid/sticky and group/other write removed.

    Owner read and write are kept. Execute bits stay only when the owner could
    execute the file. This matches tarfile's data filter, including when the
    process umask would otherwise create the file as 0666.
    """

    value = 0o644 if mode is None else mode & 0o777
    value &= 0o755
    if not value & 0o100:
        value &= ~0o111
    value |= 0o600
    return value


def _write_private_bytes(path: Path, data: bytes, mode: int) -> None:
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(path, flags, 0o600)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
    except BaseException:
        try:
            os.unlink(path)
        except OSError:
            pass
        raise
    os.chmod(path, mode)


def _tighten_tree(root: Path) -> None:
    """Drop group/other write on extracted directories and unsafe file modes.

    tarfile's data filter leaves directory modes alone, so a guest directory of
    0777 is created world-writable unless the extract step put a mode back.
    Owner access stays: ``(lstat_mode & 0o755) | 0o700`` keeps a 0700 directory
    at 0700 and a 0755 directory at 0755, including when umask is 0. Symlinks
    are not chmod'd: that would change the target.
    """

    for dirpath, _dirnames, filenames in os.walk(root):
        info = os.lstat(dirpath)
        if not stat.S_ISDIR(info.st_mode):
            continue
        lstat_mode = stat.S_IMODE(info.st_mode)
        os.chmod(dirpath, (lstat_mode & 0o755) | 0o700)
        for name in filenames:
            path = Path(dirpath) / name
            info = path.lstat()
            if stat.S_ISLNK(info.st_mode):
                continue
            if not stat.S_ISREG(info.st_mode):
                continue
            os.chmod(path, _safe_file_mode(stat.S_IMODE(info.st_mode)))


def _extract(
    archive: tarfile.TarFile,
    members: list[tarfile.TarInfo],
    dest: Path,
    refused: list[tarfile.TarInfo] | None = None,
) -> list[str]:
    """Extract guest-made members under ``dest`` without trusting them.

    Paths that escape ``dest`` abort the copy. Special files (devices, FIFOs) and links that are not safe to
    recreate are skipped and returned, so one stray link does not fail a whole directory copy: with extraction
    filters those are the links leading outside ``dest``, without them every symlink (there is no safe way to check
    where one leads). A hard link is kept only when it names a regular file extracted before it, by that file's
    path under ``dest``: callers pass its ``linkname`` already relative to ``dest`` (as ``name`` is) and normalised.
    Members in ``refused`` (also listed in ``members``, in archive order) were already ruled out by the caller: they
    are skipped where they stand, so a later hard link cannot name them either.

    ``archive.members`` is cut down to what may be extracted before ``extractall`` runs. Where the filesystem
    refuses a hard link, tarfile writes out the link's target, found by name among ``archive.members``; a member
    left out here must not be found there.
    """

    skipped: list[str] = []
    refused_ids = {id(member) for member in refused or ()}
    files: set[str] = set()  # names whose latest member so far is an extracted regular file: all a hard link may name

    def skip(member: tarfile.TarInfo) -> None:
        skipped.append(member.name)
        # tarfile looks a hard link's target up by name among all the members, skipped ones included, and writes
        # out whichever it finds (a skipped symlink too, where the filesystem refuses hard links). So once a member
        # was left out, nothing may link to its name any more.
        files.discard(posixpath.normpath(member.name))

    def admit(member: tarfile.TarInfo) -> bool:
        """Note what the member's name stands for from now on; false for a hard link to no file we extracted."""
        name = posixpath.normpath(member.name)
        if member.islnk() and member.linkname not in files:
            return False  # tarfile would raise KeyError half way through, or recreate what the target really is
        if member.isreg() or member.islnk():
            files.add(name)
        else:
            files.discard(name)
        return True

    if _HAS_FILTERS:

        def keep(member: tarfile.TarInfo, path: str) -> tarfile.TarInfo | None:
            if id(member) in refused_ids:
                skip(member)
                return None
            try:
                safe = tarfile.data_filter(member, path)
            except (tarfile.AbsoluteLinkError, tarfile.LinkOutsideDestinationError, tarfile.SpecialFileError):
                skip(member)
                return None
            if not admit(safe):
                skip(member)
                return None
            # data_filter sets a directory's mode to None, and mkdir then uses
            # 0777 masked by umask. Put the guest mode back so chmod keeps 0700
            # private. _tighten_tree applies the same mask to whatever lands.
            if safe.isdir() and member.mode is not None:
                safe.mode = (stat.S_IMODE(member.mode) & 0o755) | 0o700
            return safe

        archive.members = [member for member in members if id(member) not in refused_ids]
        archive.extractall(path=dest, members=members, filter=keep)
        return skipped

    # Python builds without extraction filters: allow regular files, folders and hard links only.
    root = dest.resolve()
    safe_members: list[tarfile.TarInfo] = []
    for member in members:
        if id(member) in refused_ids:
            skip(member)
            continue
        name = member.name
        target = (root / name).resolve()
        if Path(name).is_absolute() or ".." in Path(name).parts or (target != root and root not in target.parents):
            raise ValueError(f"Refusing to extract {name!r} from the guest: it points outside {root}")
        if not (member.isfile() or member.isdir() or member.islnk()) or not admit(member):
            skip(member)
            continue
        member.mode &= 0o755  # no setuid/setgid/sticky bits, no group/other write
        if member.isdir():
            # Owner access stays, so _tighten_tree can enter a guest folder of 0000 or 0500.
            member.mode |= 0o700
        # Never the guest's owner: -1 leaves it as is in os.chown on every Python, where older tarfile releases pass
        # None straight to chown when run as root. Empty names skip the pwd/grp lookup.
        member.uid = member.gid = -1
        member.uname = member.gname = ""
        safe_members.append(member)
    archive.members = safe_members
    if hasattr(tarfile, "fully_trusted_filter"):
        # Only reached in tests: fully_trusted_filter shipped with data_filter, so a Python that has it takes the
        # filter path above. On Python 3.14 extractall() applies the "data" filter when none is given, which drops
        # directory modes (a 0700 folder lands as 0755). These members are already vetted, so keep their modes.
        archive.extractall(path=dest, members=safe_members, filter="fully_trusted")
    else:
        archive.extractall(path=dest, members=safe_members)
    return skipped


def _retrieve_task_error(task: asyncio.Task[Any]) -> None:
    """Mark a background copy's exception as retrieved if nobody polls it.

    A copy that was handed back to the caller with an id logs its real outcome
    here. The handoff row itself only says the copy is still running.
    """

    if task.cancelled():
        return
    try:
        task.exception()
    except Exception:
        return


def _transfer_failure(result: CommandResult | BinaryCommandResult, path: str) -> RuntimeError:
    """A short copy error. A missing guest path is not a raw tar dump."""

    if isinstance(result, BinaryCommandResult):
        detail = result.stderr_bytes.decode(errors="replace")
    else:
        detail = result.stderr or result.stdout or ""
    low = detail.lower()
    if "cannot stat" in low or "no such file" in low or "cannot open" in low:
        return RuntimeError(f"No such file or directory: {path}")
    short = " ".join(detail.split())
    if len(short) > 300:
        short = short[:297] + "..."
    code = getattr(result, "returncode", None)
    return RuntimeError(short or f"Could not copy {path} (exit {code}).")


def _show_first(items: list[str]) -> str:
    shown = ", ".join(items[:5])
    if len(items) > 5:
        shown += f" and {len(items) - 5} more"
    return shown


def _copy_to_other_skip(item: str) -> bool:
    return any(item.endswith(f" ({reason})") for reason in _COPY_TO_REASONS)


def _copy_to_skip_message(skipped: list[str]) -> str:
    """User-facing note for members left out of a copy to the guest.

    Escaping symlinks keep the historical wording. FIFOs, sockets, devices
    and files whose inode no longer matches the scan are named with a reason.
    """

    if not skipped:
        return ""
    links = [item for item in skipped if not _copy_to_other_skip(item)]
    others = [item for item in skipped if _copy_to_other_skip(item)]
    parts: list[str] = []
    if links:
        parts.append("Left out symbolic links that point outside the source: " + _show_first(links))
    if others:
        parts.append("Skipped " + _show_first(others))
    return ". ".join(parts)


def _skipped_note(skipped: list[str]) -> str:
    """Tell the user which items of a directory copy were left out, and why."""

    shown = ", ".join(skipped[:5]) + (f" and {len(skipped) - 5} more" if len(skipped) > 5 else "")
    why = "links leading outside the folder, special files"
    if not _HAS_FILTERS:
        why = "symbolic links this Python cannot check, " + why
    return f"Skipped {len(skipped)} item(s) that are not safe to copy ({why}): {shown}"


def _tree_bytes(path: Path) -> int:
    if path.is_file():
        return path.stat().st_size
    total = 0
    for entry in path.rglob("*"):
        if entry.is_file():
            total += entry.stat().st_size
    return total


def _archive_ended_early(detail: str) -> bool:
    low = detail.lower()
    return (
        "unexpected eof" in low
        or "error is not recoverable" in low
        or "broken pipe" in low
        or "errno 32" in low
    )


def _copy_stopped_early(exc: BaseException) -> bool:
    """A tar stream that died mid-copy, including a broken pipe from the poll."""

    if isinstance(exc, BrokenPipeError):
        return True
    if isinstance(exc, OSError) and getattr(exc, "errno", None) == 32:
        return True
    return _archive_ended_early(str(exc))


_COPY_STOPPED_EARLY = (
    "The copy stopped early (the archive ended before it was complete). "
    "Nothing was left at the destination. Try the copy again."
)


def _partial_left(path: str) -> str:
    return (
        "The copy stopped early (the archive ended before it was complete). "
        f"A partial folder may still be in the guest at {path}. Try the copy again."
    )


def _posix_mkdir(path: str) -> list[str]:
    return ["sh", "-c", 'umask 022; mkdir -p -- "$1"', "mkdir", path]


def _posix_extract(tmp: str) -> list[str]:
    # $0 is tar, so the mode bits in the archive are masked by 022, not prlctl's 077.
    return ["sh", "-c", 'umask 022; exec "$0" --no-same-owner -xf - -C "$1"', "tar", tmp]


def _posix_promote_file(tmp: str, name: str, final: str) -> list[str]:
    script = 'umask 022; mkdir -p -- "$(dirname -- "$3")"; mv -f -- "$1/$2" "$3" && rm -rf -- "$1"'
    return ["sh", "-c", script, "mv", tmp, name, final]


def _posix_promote_dir(tmp: str, final: str) -> list[str]:
    script = 'umask 022; mkdir -p -- "$(dirname -- "$2")"; rm -rf -- "$2"; mv -- "$1" "$2"'
    return ["sh", "-c", script, "mv", tmp, final]


def _posix_remove(path: str) -> list[str]:
    return ["rm", "-rf", "--", path]


def _windows_mkdir(path: str) -> list[str]:
    return [
        "powershell.exe",
        "-NoProfile",
        "-NonInteractive",
        "-Command",
        f"New-Item -ItemType Directory -Force -Path {ps_quote(path)} | Out-Null",
    ]


def _windows_extract(tmp: str) -> list[str]:
    return ["tar.exe", "--no-same-owner", "-xf", "-", "-C", tmp]


def _windows_promote_file(tmp: str, name: str, final: str) -> list[str]:
    script = (
        f"$src = Join-Path {ps_quote(tmp)} {ps_quote(name)}; "
        f"New-Item -ItemType Directory -Force -Path (Split-Path -Parent {ps_quote(final)}) | Out-Null; "
        f"Move-Item -LiteralPath $src -Destination {ps_quote(final)} -Force; "
        f"Remove-Item -LiteralPath {ps_quote(tmp)} -Recurse -Force"
    )
    return ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script]


def _windows_promote_dir(tmp: str, final: str) -> list[str]:
    script = (
        f"New-Item -ItemType Directory -Force -Path (Split-Path -Parent {ps_quote(final)}) | Out-Null; "
        f"if (Test-Path -LiteralPath {ps_quote(final)}) {{ Remove-Item -LiteralPath {ps_quote(final)} -Recurse -Force }}; "
        f"Move-Item -LiteralPath {ps_quote(tmp)} -Destination {ps_quote(final)} -Force"
    )
    return ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script]


def _windows_remove(path: str) -> list[str]:
    return [
        "powershell.exe",
        "-NoProfile",
        "-NonInteractive",
        "-Command",
        f"Remove-Item -LiteralPath {ps_quote(path)} -Recurse -Force -ErrorAction SilentlyContinue",
    ]


@dataclass
class _CopyRun:
    vm: str
    uuid: str
    source: str
    destination: str
    bytes_total: int | None = None
    bytes_done: int = 0
    task: asyncio.Task[FileTransferResult] | None = None
    handed_off: bool = False
    on_finished: Any = None


def _split_guest_path(guest_path: str, is_windows: bool) -> tuple[str, str]:
    norm = guest_path.strip().replace("/", "\\") if is_windows else guest_path.strip()
    sep = "\\" if is_windows else "/"
    parts = norm.rstrip(sep).rsplit(sep, 1)
    if len(parts) == 2:
        parent, name = parts[0], parts[1]
        if is_windows and parent.endswith(":"):
            parent = parent + "\\"
        return parent or ("C:\\" if is_windows else "/"), name
    return ("C:\\" if is_windows else "/"), parts[0]


class FileTransferService:
    def __init__(
        self,
        vms: VmService,
        guest: GuestService,
        binary_runner: BinaryRunner = run_prlctl_binary,
    ) -> None:
        self._vms = vms
        self._guest = guest
        self._binary_runner = binary_runner
        self._copies: dict[str, _CopyRun] = {}

    def peek(self, copy_id: str) -> _CopyRun:
        run = self._copies.get(copy_id)
        if run is None:
            raise RuntimeError(
                f"No copy {copy_id!r}. It may have finished and been collected, or the server restarted and dropped it."
            )
        return run

    def _progress(self, run: _CopyRun, copy_id: str) -> FileTransferResult:
        done = run.bytes_done
        total = ""
        if run.bytes_total is not None:
            total = f" of {byte_count(run.bytes_total)}"
        return FileTransferResult(
            vm=run.vm,
            uuid=run.uuid,
            source=run.source,
            destination=run.destination,
            bytes=done,
            bytes_done=done,
            bytes_total=run.bytes_total,
            message=(
                f"Copy {copy_id} is still running ({byte_count(done)}{total} sent). "
                f"Poll with copy_id={copy_id!r}. It stops if the server restarts."
            ),
            background=True,
            copy_id=copy_id,
            complete=False,
        )

    async def _handoff(self, work: Awaitable[FileTransferResult], run: _CopyRun) -> FileTransferResult:
        """Run a copy in this process. After ~45s, return an id and keep going."""

        copy_id = "copy-" + secrets.token_hex(4)
        task = asyncio.create_task(work)

        def _finished(done: asyncio.Task[Any]) -> None:
            _retrieve_task_error(done)
            if not run.handed_off or run.on_finished is None:
                return
            try:
                if done.cancelled():
                    run.on_finished(False, "The copy was cancelled.")
                    return
                exc = done.exception()
            except Exception as exc:
                run.on_finished(False, str(exc))
                return
            if exc is not None:
                text = _COPY_STOPPED_EARLY if _copy_stopped_early(exc) else str(exc)
                run.on_finished(False, text)
                return
            try:
                result = done.result()
            except Exception as exc:
                run.on_finished(False, str(exc))
                return
            run.on_finished(True, result.message)

        task.add_done_callback(_finished)
        run.task = task
        self._copies[copy_id] = run
        try:
            result = await asyncio.wait_for(asyncio.shield(task), timeout=HANDOFF_AFTER_S)
        except asyncio.TimeoutError:
            run.handed_off = True
            return self._progress(run, copy_id).model_copy(update={
                "message": (
                    f"The copy is still running after {HANDOFF_AFTER_S:.0f}s "
                    f"({byte_count(run.bytes_done)} sent). "
                    f"It continues in this server process. Poll with copy_id={copy_id!r}. "
                    "It stops if the server restarts. "
                    "Mac-to-guest copies go through prlctl's standard input, about a few MB/s, "
                    "so a multi-gigabyte file takes a long time."
                ),
            })
        except Exception:
            self._copies.pop(copy_id, None)
            raise
        self._copies.pop(copy_id, None)
        return result

    async def copy_status(self, copy_id: str) -> FileTransferResult:
        run = self.peek(copy_id)
        task = run.task
        if task is None or not task.done():
            return self._progress(run, copy_id)
        self._copies.pop(copy_id, None)
        try:
            result = task.result()
        except Exception as exc:
            if _copy_stopped_early(exc):
                raise RuntimeError(_COPY_STOPPED_EARLY) from exc
            raise
        if not result.vm:
            result = result.model_copy(update={"vm": run.vm, "uuid": run.uuid, "source": run.source, "destination": run.destination})
        return result

    async def copy_to_guest(
        self,
        vm: str,
        host_path: str | Path,
        guest_path: str,
        *,
        user: str | None = None,
        admin: bool = False,
        timeout: float = 300.0,
        copy_id: str | None = None,
        display_name: str | None = None,
        on_finished: Any = None,
        _background: bool = True,
    ) -> FileTransferResult:
        if copy_id:
            return await self.copy_status(copy_id)
        src = Path(host_path).expanduser().resolve()
        if not src.exists():
            raise FileNotFoundError(f"Source path does not exist on host: {src}")
        _check_copy_to_source(src)
        uuid = await self._vms.resolve(vm)
        shown = display_name or vm
        total = _tree_bytes(src)
        if _background:
            run = _CopyRun(
                vm=shown, uuid=uuid, source=str(src), destination=guest_path, bytes_total=total, on_finished=on_finished
            )
            return await self._handoff(
                self._send_to_guest(
                    vm, src, guest_path, user=user, admin=admin,
                    timeout=background_copy_timeout(timeout), run=run, shown=shown,
                ),
                run,
            )
        run = _CopyRun(vm=shown, uuid=uuid, source=str(src), destination=guest_path, bytes_total=total)
        return await self._send_to_guest(
            vm, src, guest_path, user=user, admin=admin, timeout=timeout, run=run, shown=shown
        )

    async def _send_to_guest(
        self,
        vm: str,
        src: Path,
        guest_path: str,
        *,
        user: str | None,
        admin: bool,
        timeout: float,
        run: _CopyRun,
        shown: str,
    ) -> FileTransferResult:
        """Stream a tar into a temporary guest path and rename it into place.

        The archive is written to a file on the Mac and fed to prlctl in chunks.
        A failed extract deletes that temporary guest path; the destination is
        only replaced after tar exits 0.
        """

        uuid = await self._vms.resolve(vm)
        # Isolation first: nothing below reads the host tree until the VM is known not to be isolated.
        await status_for_guest_exec(self._vms, uuid)
        is_windows = (await self._vms.os_family(uuid)) == "windows"
        parent, name = _split_guest_path(guest_path, is_windows)
        sep = "\\" if is_windows else "/"
        archive_name = name if src.is_file() else ""
        total = run.bytes_total or 0
        last_error: BaseException | None = None
        for attempt in (1, 2):
            run.bytes_done = 0
            tmp = parent + sep + f".vmbridge-partial-{secrets.token_hex(4)}"
            tar_path, skipped_links = await asyncio.to_thread(self._write_tar_file, src, archive_name or None)
            try:
                made = await self._guest.execute(
                    vm,
                    _windows_mkdir(tmp) if is_windows else _posix_mkdir(tmp),
                    user=user,
                    admin=admin,
                    timeout=30.0,
                    retries=0,
                )
                if not made.ok:
                    raise RuntimeError(f"Could not create {tmp} in the guest: {made.stderr or made.stdout}")
                try:
                    result = await self._extract_tar(
                        uuid, vm, tmp, tar_path, is_windows=is_windows, user=user, admin=admin,
                        timeout=timeout, run=run,
                    )
                except Exception as exc:
                    if not await self._remove_guest(vm, tmp, is_windows=is_windows, user=user, admin=admin):
                        raise RuntimeError(_partial_left(tmp)) from exc
                    if _copy_stopped_early(exc):
                        if attempt == 1:
                            last_error = exc
                            continue
                        raise RuntimeError(_COPY_STOPPED_EARLY) from exc
                    raise
                if not result.ok:
                    if not await self._remove_guest(vm, tmp, is_windows=is_windows, user=user, admin=admin):
                        raise RuntimeError(_partial_left(tmp))
                    failure = _transfer_failure(result, guest_path)
                    if attempt == 1 and _copy_stopped_early(failure):
                        last_error = failure
                        continue
                    if _copy_stopped_early(failure):
                        raise RuntimeError(_COPY_STOPPED_EARLY) from failure
                    raise failure
                promote = (
                    _windows_promote_file(tmp, archive_name, guest_path)
                    if is_windows and src.is_file()
                    else _windows_promote_dir(tmp, guest_path)
                    if is_windows
                    else _posix_promote_file(tmp, archive_name, guest_path)
                    if src.is_file()
                    else _posix_promote_dir(tmp, guest_path)
                )
                moved = await self._guest.execute(vm, promote, user=user, admin=admin, timeout=60.0, retries=0)
                if not moved.ok:
                    if not await self._remove_guest(vm, tmp, is_windows=is_windows, user=user, admin=admin):
                        raise RuntimeError(
                            f"Could not move the copy into place: {moved.stderr or moved.stdout} "
                            f"A partial folder may still be in the guest at {tmp}."
                        )
                    raise RuntimeError(f"Could not move the copy into place: {moved.stderr or moved.stdout}")
                run.bytes_done = max(run.bytes_done, total)
                message = f"Transferred {byte_count(total)} from host '{src.name}' to guest '{guest_path}'"
                note = _copy_to_skip_message(skipped_links)
                if note:
                    message += ". " + note
                return FileTransferResult(
                    vm=shown,
                    uuid=uuid,
                    source=str(src),
                    destination=guest_path,
                    bytes=total,
                    bytes_done=total,
                    bytes_total=total,
                    message=message,
                )
            finally:
                tar_path.unlink(missing_ok=True)
        raise RuntimeError(
            "The copy stopped early (the archive ended before it was complete). "
            "Nothing was left at the destination. Try the copy again."
        ) from last_error

    def _write_tar_file(self, src: Path, archive_name: str | None) -> tuple[Path, list[str]]:
        """Write the archive to a temp file. The whole tar is not kept in memory.

        Symbolic links whose target is outside ``src``, or whose stored target
        would land outside the archive root, are omitted. The tree is scanned
        first and each member's device and inode are recorded. Members are
        then opened from a root directory fd, one component at a time, with
        ``O_NOFOLLOW`` on every component. ``fstat`` of that fd must match the
        scan, so a parent directory swapped for a symlink is not followed and
        an outside file is not packed under the old name. FIFOs, sockets and
        device nodes are named in the skipped list and are not opened for
        reading. Member names that are absolute or contain ``..`` are refused.
        The top-level path is already resolved by the caller, so a file the
        user named via a symlink is copied as that file's bytes.
        """

        if archive_name is not None and _unsafe_arcname(archive_name):
            raise ValueError(f"Refusing to archive {archive_name!r}: it would land outside the guest folder")
        _check_copy_to_source(src)
        handle = tempfile.NamedTemporaryFile(prefix="vmbridge-tar-", delete=False)
        handle.close()
        path = Path(handle.name)
        os.chmod(path, 0o600)
        skipped: list[str] = []
        root = src.parent.resolve() if archive_name is not None else src.resolve()
        root_fd: int | None = None
        try:
            root_fd = os.open(root, _directory_flags())
            members = _scan_copy_to_members(root, archive_name, src)
            with tarfile.open(path, mode="w") as archive:
                for member in members:
                    _add_archive_member(archive, root, root_fd, member, skipped)
        except BaseException:
            path.unlink(missing_ok=True)
            raise
        finally:
            if root_fd is not None:
                os.close(root_fd)
        return path, skipped

    async def _extract_tar(
        self,
        uuid: str,
        vm: str,
        tmp: str,
        tar_path: Path,
        *,
        is_windows: bool,
        user: str | None,
        admin: bool,
        timeout: float,
        run: _CopyRun,
    ) -> BinaryCommandResult:
        argv = _windows_extract(tmp) if is_windows else _posix_extract(tmp)

        def note(count: int) -> None:
            run.bytes_done += count

        if self._binary_runner is run_prlctl_binary:
            return await self._guest.execute_binary(
                uuid, argv, user=user, admin=admin, timeout=timeout, stdin_path=tar_path, on_stdin=note, retries=0
            )
        user_args = ["--user", user] if user else ([] if is_windows else ["--current-user"])
        data = tar_path.read_bytes()
        note(len(data))
        await status_for_guest_exec(self._vms, uuid)
        return await self._binary_runner(
            "exec", uuid, *user_args, *argv, timeout=timeout, stdin=data
        )

    async def _remove_guest(self, vm: str, path: str, *, is_windows: bool, user: str | None, admin: bool) -> bool:
        """Delete a partial guest folder. True only when that delete succeeded."""

        for attempt in range(3):
            try:
                result = await self._guest.execute(
                    vm,
                    _windows_remove(path) if is_windows else _posix_remove(path),
                    user=user,
                    admin=admin,
                    timeout=30.0,
                    retries=1,
                )
                if result.ok:
                    return True
            except AssertionError:
                raise
            except Exception:
                pass
            if attempt < 2:
                await asyncio.sleep(0.3 * (attempt + 1))
        return False

    async def copy_from_guest(
        self,
        vm: str,
        guest_path: str,
        host_path: str | Path,
        *,
        user: str | None = None,
        admin: bool = False,
        timeout: float = 300.0,
        copy_id: str | None = None,
        display_name: str | None = None,
        on_finished: Any = None,
        _background: bool = True,
        _run: _CopyRun | None = None,
    ) -> FileTransferResult:
        if copy_id:
            return await self.copy_status(copy_id)
        uuid = await self._vms.resolve(vm)
        shown = display_name or vm
        if _background:
            run = _CopyRun(
                vm=shown, uuid=uuid, source=guest_path, destination=str(host_path), on_finished=on_finished
            )
            return await self._handoff(
                self.copy_from_guest(
                    vm, guest_path, host_path, user=user, admin=admin,
                    timeout=background_copy_timeout(timeout), display_name=shown, _background=False, _run=run,
                ),
                run,
            )
        await status_for_guest_exec(self._vms, uuid)
        is_windows = (await self._vms.os_family(uuid)) == "windows"

        parent_dir, target_name = _split_guest_path(guest_path, is_windows)
        tar_bin = "tar.exe" if is_windows else "tar"
        user_args = ["--user", user] if user else ([] if is_windows else ["--current-user"])

        # Stream tar archive out of guest
        if self._binary_runner is run_prlctl_binary:
            result = await self._guest.execute_binary(
                uuid, [tar_bin, "-cf", "-", "-C", parent_dir, target_name], user=user, admin=admin, timeout=timeout
            )
        else:  # injected runner (tests); isolation already checked via status_for_guest_exec
            result = await self._binary_runner(
                "exec", uuid, *user_args, tar_bin, "-cf", "-", "-C", parent_dir, target_name, timeout=timeout
            )
        if not result.ok:
            raise _transfer_failure(result, guest_path)
        if _run is not None:
            _run.bytes_done = len(result.stdout_bytes)
            _run.bytes_total = len(result.stdout_bytes)

        dest = Path(host_path).expanduser().resolve()
        # The guest archive is in hand. Only then create the Mac folder, and write
        # to a temporary name so a failed extract is not left under the final path.
        dest.parent.mkdir(parents=True, exist_ok=True)
        staging = dest.with_name(f".vmbridge-partial-{secrets.token_hex(4)}-{dest.name}")

        total_bytes = 0
        skipped: list[str] = []
        try:
            with tarfile.open(fileobj=io.BytesIO(result.stdout_bytes), mode="r") as archive:
                members = archive.getmembers()
                for member in members:
                    total_bytes += member.size

                first = _tar_path(members[0].name).rstrip("/") if members else ""
                single = len(members) == 1 and first == target_name
                if single and (members[0].issym() or members[0].islnk()):
                    raise ValueError(
                        f"'{guest_path}' is a link to '{members[0].linkname}' in the guest; copy that path instead."
                    )
                if single and not members[0].isdir():
                    if not members[0].isfile():
                        raise ValueError(f"'{guest_path}' is not a regular file or folder in the guest.")
                    extracted = archive.extractfile(members[0])
                    if extracted:
                        _write_private_bytes(staging, extracted.read(), _safe_file_mode(members[0].mode))
                        staging.replace(dest)
                else:
                    # cp -R semantics: host_path becomes the copy of the guest
                    # directory, so strip the archive's top-level folder name.
                    # 0700 here, not mkdir's 0777: umask 0 would otherwise leave
                    # the staging directory world-writable while it is filled.
                    os.mkdir(staging, 0o700)
                    prefix = target_name.rstrip("/\\") + "/"
                    selected = []
                    refused = []
                    for member in members:
                        name = _tar_path(member.name)
                        if name.rstrip("/") == target_name.rstrip("/\\"):
                            continue
                        if name.startswith(prefix):
                            member.name = name[len(prefix):]
                        if member.islnk():
                            # A hard link names another member of the archive, so it gets the same treatment as a
                            # name (tarfile looks the target up among the renamed members and raises KeyError
                            # otherwise). tar only links to members of the folder it archives; anything that does not
                            # lead into the folder is unsafe, so it is skipped and reported. _extract skips it in
                            # its place, so a later link to its name is refused too.
                            link = posixpath.normpath(_tar_path(member.linkname))
                            if not link.startswith(prefix):
                                refused.append(member)
                            else:
                                member.linkname = link[len(prefix):]
                        selected.append(member)
                    skipped += _extract(archive, selected, staging, refused)
                    _tighten_tree(staging)
                    if dest.exists():
                        if dest.is_dir():
                            shutil.rmtree(dest)
                        else:
                            dest.unlink()
                    staging.rename(dest)
        finally:
            if staging.exists():
                if staging.is_dir():
                    shutil.rmtree(staging, ignore_errors=True)
                else:
                    staging.unlink(missing_ok=True)

        message = f"Transferred {byte_count(total_bytes)} from guest '{guest_path}' to host '{dest}'"
        if skipped:
            message += f". {_skipped_note(skipped)}"
        return FileTransferResult(
            vm=shown,
            uuid=uuid,
            source=guest_path,
            destination=str(dest),
            bytes=total_bytes,
            bytes_done=total_bytes,
            bytes_total=total_bytes,
            message=message,
        )
