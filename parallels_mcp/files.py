"""Read, write and list files inside a guest, plus handing files to the user.

Everything goes through Parallels Tools exec (no network shares, no SMB
credentials). Paths are passed as quoted arguments, never interpolated into a
shell script, so any file name is safe.
"""

from __future__ import annotations

import base64
from datetime import datetime, timezone
import json
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict

from .guest import GuestService, ps_quote
from .paths import outbox_dir

DEFAULT_READ_BYTES = 256 * 1024
MAX_READ_BYTES = 4 * 1024 * 1024
WINDOWS_CHUNK = 6000  # base64 characters per command line on Windows


class GuestFileError(RuntimeError):
    """A guest file operation failed."""


class FileReadResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    vm: str
    path: str
    size: int
    offset: int
    bytes_read: int
    encoding: Literal["utf-8", "base64"]
    content: str
    eof: bool


class FileWriteResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    vm: str
    path: str
    bytes_written: int
    appended: bool


class DirEntry(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    type: Literal["file", "dir", "link", "other"]
    size: int | None = None
    modified: str | None = None


class DirListing(BaseModel):
    model_config = ConfigDict(extra="forbid")

    vm: str
    path: str
    entries: list[DirEntry]
    truncated: bool


_READ_POSIX = r"""
f=$1; off=$2; n=$3
# [ ! -e ] is also true when a parent directory is not searchable, so a file
# that exists in /root was reported as missing. Check the parent first.
parent=$(dirname -- "$f")
if [ ! -e "$parent" ]; then echo "No such file: $f" >&2; exit 2; fi
if [ ! -x "$parent" ]; then echo "Permission denied as $(id -un); pass admin=true" >&2; exit 13; fi
if [ ! -e "$f" ]; then echo "No such file: $f" >&2; exit 2; fi
if [ -d "$f" ]; then echo "Is a directory: $f" >&2; exit 3; fi
if [ ! -r "$f" ]; then echo "Permission denied as $(id -un); pass admin=true" >&2; exit 13; fi
size=$(wc -c < "$f" | tr -d ' ') || { echo "Permission denied as $(id -un); pass admin=true" >&2; exit 13; }
echo "$size"
tail -c +$((off + 1)) -- "$f" | head -c "$n" | base64 | tr -d '\n'
"""

_WRITE_POSIX = r"""
umask 022
f=$1; mode=$2
if [ "$3" = "1" ]; then mkdir -p -- "$(dirname -- "$f")" || exit 5; fi
if [ "$mode" = "append" ]; then cat >> "$f"; else cat > "$f"; fi || exit 6
wc -c < "$f" | tr -d ' '
"""

_LIST_LINUX = r"""
d=$1; limit=$2
if [ ! -e "$d" ]; then echo "No such file or directory: $d" >&2; exit 2; fi
if [ ! -d "$d" ]; then echo "Not a directory: $d" >&2; exit 3; fi
if [ ! -r "$d" ] || [ ! -x "$d" ]; then echo "Permission denied as $(id -un); pass admin=true" >&2; exit 13; fi
find "$d" -mindepth 1 -maxdepth 1 -printf '%y\t%s\t%T@\t%f\n' | sort -t "$(printf '\t')" -k4 | head -n "$limit"
"""

_LIST_MACOS = r"""
d=$1; limit=$2
if [ ! -e "$d" ]; then echo "No such file or directory: $d" >&2; exit 2; fi
if [ ! -d "$d" ]; then echo "Not a directory: $d" >&2; exit 3; fi
if [ ! -r "$d" ] || [ ! -x "$d" ]; then echo "Permission denied as $(id -un); pass admin=true" >&2; exit 13; fi
cd "$d" || { echo "Permission denied as $(id -un); pass admin=true" >&2; exit 13; }
ls -A | head -n "$limit" | while IFS= read -r name; do
  stat -f '%HT%t%z%t%m%t%N' -- "$name" 2>/dev/null
done
"""


def _posix_type(code: str) -> str:
    return {"f": "file", "d": "dir", "l": "link"}.get(code, "other")


def _mac_type(name: str) -> str:
    lowered = name.lower()
    if lowered.startswith("regular"):
        return "file"
    if lowered.startswith("directory"):
        return "dir"
    if lowered.startswith("symbolic"):
        return "link"
    return "other"


def _iso(epoch: str) -> str | None:
    try:
        return datetime.fromtimestamp(float(epoch), tz=timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
    except (TypeError, ValueError, OSError):
        return None


def _aligned_decode(data: bytes, *, complete: bool) -> tuple[str, Literal["utf-8", "base64"], int]:
    """UTF-8 text even when the chunk splits a character at either edge.

    A leading continuation byte (the read started in the middle of a character)
    is skipped in the text and still counted in ``bytes_read``, so the next read
    starts after it. A trailing character cut by ``max_bytes`` is left for the
    next read. Truly binary bytes stay base64.
    """

    lead = 0
    while lead < len(data) and lead < 3 and 0x80 <= data[lead] <= 0xBF:
        lead += 1
    content, encoding, used = _decode(data[lead:], complete=complete)
    if encoding == "utf-8":
        return content, encoding, lead + used
    if lead:
        return base64.b64encode(data).decode("ascii"), "base64", len(data)
    return content, encoding, used


def _decode(data: bytes, *, complete: bool = True) -> tuple[str, Literal["utf-8", "base64"], int]:
    """(content, encoding, bytes used): text when the bytes are UTF-8, else base64.

    For a chunk that is not the end of the file (``complete=False``), a character
    cut off by the chunk boundary is left for the next read instead of turning the
    whole chunk into base64.
    """

    try:
        return data.decode("utf-8"), "utf-8", len(data)
    except UnicodeDecodeError as exc:
        if not complete and exc.reason == "unexpected end of data" and 0 < exc.start >= len(data) - 3:
            head = data[: exc.start]
            try:
                return head.decode("utf-8"), "utf-8", len(head)
            except UnicodeDecodeError:
                pass
        return base64.b64encode(data).decode("ascii"), "base64", len(data)


class GuestFileService:
    def __init__(self, guest: GuestService) -> None:
        self._guest = guest

    async def read(
        self,
        vm: str,
        path: str,
        *,
        offset: int = 0,
        max_bytes: int = DEFAULT_READ_BYTES,
        admin: bool = False,
    ) -> FileReadResult:
        if offset < 0:
            raise ValueError("offset must be >= 0")
        max_bytes = max(1, min(int(max_bytes), MAX_READ_BYTES))
        family = await self._guest.vms.os_family(vm)
        if family == "windows":
            script = (
                f"$p = {ps_quote(path)}; "
                "try { $item = Get-Item -LiteralPath $p -Force -ErrorAction Stop } catch { "
                "if ($_.Exception.Message -match 'denied|Denied|Unauthorized') { "
                "[Console]::Error.WriteLine('Permission denied as ' + [Environment]::UserName + '; pass admin=true'); exit 13 } "
                "else { [Console]::Error.WriteLine('No such file: ' + $p); exit 2 } }; "
                "if ($item.PSIsContainer) { [Console]::Error.WriteLine('Is a directory: ' + $p); exit 3 }; "
                "$fs = [IO.File]::Open($p, 'Open', 'Read', 'ReadWrite'); try { "
                f"$size = $fs.Length; [void]$fs.Seek({offset}, 'Begin'); $buf = New-Object byte[] {max_bytes}; "
                "$n = $fs.Read($buf, 0, $buf.Length); [Console]::Out.WriteLine($size); "
                "[Console]::Out.Write([Convert]::ToBase64String($buf, 0, $n)) } finally { $fs.Close() }"
            )
            result = await self._guest.run_shell(vm, script, admin=admin, output_limit=MAX_READ_BYTES * 2)
        else:
            result = await self._guest.execute(
                vm,
                ["sh", "-c", _READ_POSIX, "pmcp-read", path, str(offset), str(max_bytes)],
                admin=admin,
                output_limit=MAX_READ_BYTES * 2,
            )
        if not result.ok:
            raise GuestFileError(result.stderr or f"could not read {path} (exit {result.returncode})")
        first, _, rest = result.stdout.partition("\n")
        try:
            size = int(first.strip())
        except ValueError as exc:
            raise GuestFileError(f"unexpected output while reading {path}: {result.stdout[:200]!r}") from exc
        data = base64.b64decode(rest.strip() or b"")
        content, encoding, used = _aligned_decode(data, complete=offset + len(data) >= size)
        return FileReadResult(
            vm=vm,
            path=path,
            size=size,
            offset=offset,
            bytes_read=used,
            encoding=encoding,
            content=content,
            eof=offset + used >= size,
        )

    async def write(
        self,
        vm: str,
        path: str,
        content: str | bytes,
        *,
        append: bool = False,
        make_dirs: bool = True,
        admin: bool = False,
    ) -> FileWriteResult:
        data = content.encode("utf-8") if isinstance(content, str) else bytes(content)
        family = await self._guest.vms.os_family(vm)
        if family == "windows":
            encoded = base64.b64encode(data).decode("ascii")
            chunks = [encoded[i : i + WINDOWS_CHUNK] for i in range(0, len(encoded), WINDOWS_CHUNK)] or [""]
            for index, chunk in enumerate(chunks):
                mode = "Append" if (append or index > 0) else "Create"
                script = (
                    f"$p = {ps_quote(path)}; "
                    + ("$d = Split-Path -Parent $p; if ($d -and -not (Test-Path -LiteralPath $d)) { New-Item -ItemType Directory -Force -Path $d | Out-Null }; " if make_dirs and index == 0 else "")
                    + f"$b = [Convert]::FromBase64String('{chunk}'); "
                    f"$fs = [IO.File]::Open($p, '{mode}', 'Write'); try {{ $fs.Write($b, 0, $b.Length) }} finally {{ $fs.Close() }}"
                )
                result = await self._guest.run_shell(vm, script, admin=admin)
                if not result.ok:
                    raise GuestFileError(result.stderr or f"could not write {path} (exit {result.returncode})")
            return FileWriteResult(vm=vm, path=path, bytes_written=len(data), appended=append)

        result = await self._guest.execute(
            vm,
            ["sh", "-c", _WRITE_POSIX, "pmcp-write", path, "append" if append else "replace", "1" if make_dirs else "0"],
            admin=admin,
            stdin=data,
        )
        if not result.ok:
            raise GuestFileError(result.stderr or f"could not write {path} (exit {result.returncode})")
        return FileWriteResult(vm=vm, path=path, bytes_written=len(data), appended=append)

    async def list_dir(self, vm: str, path: str, *, limit: int = 500, admin: bool = False) -> DirListing:
        limit = max(1, min(int(limit), 5000))
        family = await self._guest.vms.os_family(vm)
        entries: list[DirEntry] = []
        if family == "windows":
            script = (
                f"Get-ChildItem -LiteralPath {ps_quote(path)} -Force -ErrorAction Stop | Select-Object -First {limit + 1} | "
                "ForEach-Object { [pscustomobject]@{ n = $_.Name; d = $_.PSIsContainer; l = [bool]($_.Attributes -band [IO.FileAttributes]::ReparsePoint); "
                "s = $(if ($_.PSIsContainer) { $null } else { $_.Length }); m = $_.LastWriteTimeUtc.ToString('o') } } | ConvertTo-Json -Compress -Depth 2"
            )
            result = await self._guest.run_shell(vm, script, admin=admin, output_limit=2_000_000)
            if not result.ok:
                raise GuestFileError(result.stderr or f"could not list {path}")
            raw = json.loads(result.stdout or "[]")
            for item in raw if isinstance(raw, list) else [raw]:
                kind = "link" if item.get("l") else "dir" if item.get("d") else "file"
                entries.append(DirEntry(name=item.get("n", ""), type=kind, size=item.get("s"), modified=item.get("m")))
        else:
            script = _LIST_MACOS if family == "macos" else _LIST_LINUX
            result = await self._guest.execute(
                vm, ["sh", "-c", script, "pmcp-ls", path, str(limit + 1)], admin=admin, output_limit=2_000_000
            )
            if not result.ok:
                raise GuestFileError(result.stderr or f"could not list {path}")
            for line in result.stdout.splitlines():
                parts = line.split("\t")
                if len(parts) < 4:
                    continue
                kind, size, mtime, name = parts[0], parts[1], parts[2], "\t".join(parts[3:])
                entries.append(
                    DirEntry(
                        name=name,
                        type=_mac_type(kind) if family == "macos" else _posix_type(kind),
                        size=int(size) if size.isdigit() else None,
                        modified=_iso(mtime),
                    )
                )
        truncated = len(entries) > limit
        return DirListing(vm=vm, path=path, entries=entries[:limit], truncated=truncated)


def outbox_target(vm_name: str, guest_path: str, *, create: bool = True) -> Path:
    """Where a file sent from a guest lands on the Mac (never overwrites).

    ``create=False`` only chooses the path. The folder is created after the guest
    file is known to exist, so a missing source does not leave an empty directory.
    """

    safe_vm = "".join(c if c.isalnum() or c in " -_." else "_" for c in vm_name).strip()
    if safe_vm in {"", ".", ".."}:
        safe_vm = "VM"  # never the outbox itself or its parent
    name = guest_path.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1] or "file"
    name = "".join(c if c not in '/:\0' else "_" for c in name)
    if name in {"", ".", ".."}:
        name = "file"
    folder = outbox_dir(create=create) / safe_vm
    if create:
        folder.mkdir(parents=True, exist_ok=True)
    target = folder / name
    stem, suffix = target.stem, target.suffix
    counter = 2
    while target.exists():
        target = folder / f"{stem} ({counter}){suffix}"
        counter += 1
    return target


def describe_listing(listing: DirListing) -> dict[str, Any]:
    return listing.model_dump()
