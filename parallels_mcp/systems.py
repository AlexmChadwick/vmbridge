"""Guided VM creation: pick a system, and the image is downloaded and a VM set up.

VMBridge installs macOS, Windows 11, Ubuntu, Fedora and more from a menu. Here the
catalog resolves the current image from each vendor's own index (checksums
included where published), downloads it with resume support, creates a Parallels
VM with sensible hardware, attaches the installer and starts it. The installer
itself then runs in the VM, where an agent can drive it with the screen tools.

Windows 11 is not in the catalog: Microsoft only hands out ARM64 media through
an interactive page, and Parallels' own "Get Windows 11 from Microsoft" does it
best. Pass any ISO you already have with ``image_path`` instead.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import hashlib
import json
import os
from pathlib import Path
import platform
import plistlib
import re
import time
from typing import Any, Awaitable, Callable, Literal
import urllib.error
import urllib.request

from pydantic import BaseModel, ConfigDict

from .brand import REPO_URL, first_env
from .prl import PrlCommandError, run_prlctl
from .vm import VmService

ProgressFn = Callable[[float, float | None, str], Awaitable[None]]
USER_AGENT = f"vmbridge (+{REPO_URL})"


def _arm() -> bool:
    return platform.machine().lower() in {"arm64", "aarch64"}


def images_dir() -> Path:
    override = first_env("VMBRIDGE_IMAGES", "PARALLELS_MCP_IMAGES")
    path = Path(override).expanduser() if override else Path.home() / "Downloads" / "VMBridge Images"
    path.mkdir(parents=True, exist_ok=True)
    return path


@dataclass
class ResolvedImage:
    system: str
    name: str
    url: str
    filename: str
    kind: str  # "iso" | "ipsw"
    distribution: str  # prlctl --distribution, or "macos"
    sha256: str | None = None
    size: int | None = None
    notes: str = ""


@dataclass
class SystemEntry:
    id: str
    name: str
    family: str
    kind: str
    distribution: str
    resolver: Callable[[], Awaitable[ResolvedImage]]
    defaults: dict[str, int] = field(default_factory=dict)
    notes: str = ""


async def _fetch(url: str, timeout: float = 30.0) -> bytes:
    def get() -> bytes:
        request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.read()

    return await asyncio.to_thread(get)


def _is_reset(exc: BaseException) -> bool:
    text = str(exc).lower()
    return isinstance(exc, ConnectionResetError) or "connection reset" in text or "reset by peer" in text


async def _content_length(url: str, timeout: float = 20.0) -> int | None:
    """Size from a HEAD Content-Length. One retry when the connection is reset."""

    def once() -> int | None:
        request = urllib.request.Request(url, method="HEAD", headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(request, timeout=timeout) as response:
            total = response.headers.get("Content-Length")
        if total and str(total).isdigit():
            return int(total)
        return None

    try:
        return await asyncio.to_thread(once)
    except Exception as exc:
        if not _is_reset(exc):
            return None
        try:
            return await asyncio.to_thread(once)
        except Exception:
            return None


async def _sha_from_sums(sums_url: str, filename: str) -> str | None:
    try:
        text = (await _fetch(sums_url)).decode("utf-8", "replace")
    except Exception:
        return None
    for line in text.splitlines():
        parts = line.replace("*", " ").split()
        if len(parts) >= 2 and parts[-1] == filename and re.fullmatch(r"[0-9a-f]{64}", parts[0]):
            return parts[0]
    return None


def _newest(names: list[str], prefix: str) -> str:
    """The highest version among image file names that start ``prefix`` + version.

    Compares only the version right after the prefix, numerically and part by part
    ("12.10.0" > "12.9.0", "24.04.2" > "24.04", "2025.1c" > "2025.1"), so the
    architecture and other numbers in the name never count.
    """

    def key(name: str) -> tuple[tuple[int, str], ...]:
        version = re.match(re.escape(prefix) + r"([0-9][0-9a-z.]*?)(?:-|\.iso$)", name)
        parts = version.group(1).split(".") if version else []
        out = []
        for part in parts:
            digits = re.match(r"\d*", part).group(0)
            out.append((int(digits) if digits else -1, part[len(digits):]))
        return tuple(out)

    return max(names, key=key)


def _ubuntu(release: str, point_glob: str) -> Callable[[], Awaitable[ResolvedImage]]:
    async def resolve() -> ResolvedImage:
        arch = "arm64" if _arm() else "amd64"
        base = f"https://cdimage.ubuntu.com/releases/{release}/release/" if _arm() else f"https://releases.ubuntu.com/{release}/"
        index = (await _fetch(base)).decode("utf-8", "replace")
        names = sorted(set(re.findall(rf"ubuntu-{re.escape(point_glob)}[0-9.]*-desktop-{arch}\.iso", index)))
        if not names:
            raise RuntimeError(f"No Ubuntu {release} desktop image found at {base}")
        filename = _newest(names, "ubuntu-")
        point = filename.split("-")[1]
        image_url = base + filename
        return ResolvedImage(
            system=f"ubuntu-{release}", name=f"Ubuntu {point} LTS Desktop", url=image_url, filename=filename,
            kind="iso", distribution="ubuntu", sha256=await _sha_from_sums(base + "SHA256SUMS", filename),
            size=await _content_length(image_url),
        )

    return resolve


async def _fedora() -> ResolvedImage:
    arch = "aarch64" if _arm() else "x86_64"
    releases = json.loads(await _fetch("https://fedoraproject.org/releases.json"))
    rows = [
        r for r in releases
        if r.get("variant") == "Workstation" and r.get("arch") == arch and str(r.get("link", "")).endswith(".iso") and str(r.get("version", "")).isdigit()
    ]
    if not rows:
        raise RuntimeError("Fedora's release index lists no Workstation image for this Mac")
    best = max(rows, key=lambda r: int(r["version"]))
    filename = best["link"].rsplit("/", 1)[-1]
    listed = int(best["size"]) if str(best.get("size", "")).isdigit() else None
    return ResolvedImage(
        system="fedora", name=f"Fedora Workstation {best['version']}", url=best["link"], filename=filename, kind="iso",
        distribution="fedora", sha256=best.get("sha256"), size=listed if listed is not None else await _content_length(best["link"]),
    )


async def _debian() -> ResolvedImage:
    arch = "arm64" if _arm() else "amd64"
    base = f"https://cdimage.debian.org/debian-cd/current/{arch}/iso-cd/"
    index = (await _fetch(base)).decode("utf-8", "replace")
    names = sorted(set(re.findall(rf"debian-[0-9.]+-{arch}-netinst\.iso", index)))
    if not names:
        raise RuntimeError(f"No Debian netinst image found at {base}")
    filename = _newest(names, "debian-")
    image_url = base + filename
    return ResolvedImage(
        system="debian", name="Debian (netinst)", url=image_url, filename=filename, kind="iso", distribution="debian",
        sha256=await _sha_from_sums(base + "SHA256SUMS", filename), size=await _content_length(image_url),
        notes="Network installer: needs internet during setup.",
    )


async def _kali() -> ResolvedImage:
    arch = "arm64" if _arm() else "amd64"
    base = "https://cdimage.kali.org/current/"
    index = (await _fetch(base)).decode("utf-8", "replace")
    names = sorted(set(re.findall(rf"kali-linux-[0-9a-z.]+-installer-{arch}\.iso", index)))
    if not names:
        raise RuntimeError("No Kali installer image found")
    filename = _newest(names, "kali-linux-")
    image_url = base + filename
    return ResolvedImage(
        system="kali", name="Kali Linux", url=image_url, filename=filename, kind="iso", distribution="kali",
        sha256=await _sha_from_sums(base + "SHA256SUMS", filename), size=await _content_length(image_url),
    )


def _macos_notes(warning: str, size: int | None) -> str:
    """Size from the catalog's Content-Length. Do not invent a size when it is missing."""

    if size:
        gib = max(1, round(size / (1024 ** 3)))
        size_note = f"About {gib} GB. Setup Assistant runs on first boot."
    else:
        size_note = "Setup Assistant runs on first boot."
    warning = (warning or "").strip()
    return f"{warning} {size_note}".strip() if warning else size_note


async def _macos() -> ResolvedImage:
    if not _arm():
        raise RuntimeError("macOS VMs from restore images need an Apple silicon Mac.")
    catalog = plistlib.loads(await _fetch("https://mesu.apple.com/assets/macos/com_apple_macOSIPSW/com_apple_macOSIPSW.xml"))
    found: list[tuple[list[int], str, str]] = []
    for version in (catalog.get("MobileDeviceSoftwareVersionsByVersion") or {}).values():
        for entries in (version.get("MobileDeviceSoftwareVersions") or {}).values():
            for info in entries.values():
                restore = info.get("Restore") if isinstance(info, dict) else None
                if restore and str(restore.get("FirmwareURL", "")).endswith(".ipsw"):
                    numbers = [int(x) for x in str(restore.get("ProductVersion", "0")).split(".") if x.isdigit()]
                    found.append((numbers, str(restore.get("ProductVersion")), restore["FirmwareURL"]))
    if not found:
        raise RuntimeError("Apple's restore image catalog listed no macOS images")
    numbers, version, url = max(found, key=lambda item: item[0])
    host = [int(x) for x in platform.mac_ver()[0].split(".") if x.isdigit()]
    notes = "" if not host or numbers[:1] <= host[:1] else f"macOS {version} is newer than this Mac's macOS; Apple requires the host to be at least as new."
    size = await _content_length(url)
    return ResolvedImage(
        system="macos", name=f"macOS {version}", url=url, filename=url.rsplit("/", 1)[-1], kind="ipsw", distribution="macos",
        size=size,
        notes=_macos_notes(notes, size),
    )


CATALOG: dict[str, SystemEntry] = {
    "ubuntu-24.04": SystemEntry("ubuntu-24.04", "Ubuntu 24.04 LTS Desktop", "linux", "iso", "ubuntu", _ubuntu("24.04", "24.04"), {"cpus": 4, "memory_mb": 4096, "disk_gb": 64}),
    "ubuntu-26.04": SystemEntry("ubuntu-26.04", "Ubuntu 26.04 LTS Desktop", "linux", "iso", "ubuntu", _ubuntu("26.04", "26.04"), {"cpus": 4, "memory_mb": 4096, "disk_gb": 64}),
    "fedora": SystemEntry("fedora", "Fedora Workstation (latest)", "linux", "iso", "fedora", _fedora, {"cpus": 4, "memory_mb": 4096, "disk_gb": 64}),
    "debian": SystemEntry("debian", "Debian (latest, netinst)", "linux", "iso", "debian", _debian, {"cpus": 2, "memory_mb": 2048, "disk_gb": 32}),
    "kali": SystemEntry("kali", "Kali Linux (latest)", "linux", "iso", "kali", _kali, {"cpus": 4, "memory_mb": 4096, "disk_gb": 64}),
    "macos": SystemEntry("macos", "macOS (latest supported)", "macos", "ipsw", "macos", _macos, {"cpus": 4, "memory_mb": 8192}),
}


class CreateResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    uuid: str | None
    system: str | None
    image: str
    # "verified": matched the vendor's SHA-256; "unavailable": the vendor publishes none (or it could not be
    # fetched), so the download was not checked; "not applicable": the user's own image_path.
    checksum: Literal["verified", "unavailable", "not applicable"] = "not applicable"
    started: bool
    message: str
    next_steps: list[str]


async def list_systems(resolve: bool = False) -> list[dict[str, Any]]:
    rows = []
    for entry in CATALOG.values():
        row: dict[str, Any] = {"id": entry.id, "name": entry.name, "family": entry.family, "kind": entry.kind, "defaults": entry.defaults}
        if resolve:
            try:
                image = await entry.resolver()
                cached = images_dir() / image.filename
                row.update(version=image.name, url=image.url, size=image.size, downloaded=cached.exists(), notes=image.notes)
            except Exception as exc:
                row["error"] = str(exc)
        rows.append(row)
    rows.append({"id": "windows-11", "name": "Windows 11", "family": "windows", "kind": "iso", "available": False,
                 "notes": "Use Parallels' File › New › Get Windows 11 from Microsoft, or pass image_path to an ISO you have."})
    return rows


async def download(image: ResolvedImage, progress: ProgressFn | None = None) -> Path:
    """Download (resuming a partial file) and verify the SHA-256 when published."""

    target = images_dir() / image.filename
    if target.exists() and (image.size is None or target.stat().st_size == image.size):
        return target
    partial = target.with_suffix(target.suffix + ".part")
    loop = asyncio.get_running_loop()

    def run() -> int | None:
        """Download into ``partial``; returns the expected total size when known."""

        start = partial.stat().st_size if partial.exists() else 0
        headers = {"User-Agent": USER_AGENT}
        if start:
            headers["Range"] = f"bytes={start}-"
        request = urllib.request.Request(image.url, headers=headers)
        try:
            response = urllib.request.urlopen(request, timeout=60)
        except urllib.error.HTTPError as exc:
            if exc.code == 416 and start:  # nothing left to fetch: the partial file is complete
                return image.size or start
            raise
        with response:
            if start and response.status != 206:
                start = 0
            total = response.headers.get("Content-Length")
            total_bytes = (int(total) + start) if total and total.isdigit() else image.size
            mode = "ab" if start else "wb"
            done = start
            last = 0.0
            with open(partial, mode) as handle:
                while True:
                    chunk = response.read(1 << 20)
                    if not chunk:
                        break
                    handle.write(chunk)
                    done += len(chunk)
                    now = time.monotonic()
                    if progress and now - last > 2:
                        last = now
                        asyncio.run_coroutine_threadsafe(
                            progress(done, total_bytes, f"Downloading {image.filename}: {done / 1e9:.2f} GB"), loop
                        )
            return total_bytes

    expected = await asyncio.to_thread(run)
    have = partial.stat().st_size if partial.exists() else 0
    if expected and have != expected:
        # Keep the partial file: running the same request again resumes it.
        raise RuntimeError(
            f"The download of {image.filename} stopped early ({have:,} of {expected:,} bytes). Run it again to resume."
        )
    if image.sha256:
        if progress:
            await progress(0, None, "Verifying checksum")
        digest = await asyncio.to_thread(_sha256, partial)
        if digest != image.sha256:
            partial.unlink(missing_ok=True)
            raise RuntimeError(f"Checksum mismatch for {image.filename}; the download was discarded. Try again.")
    partial.replace(target)
    return target


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1 << 22), b""):
            h.update(block)
    return h.hexdigest()


async def create_vm(
    vms: VmService,
    name: str,
    *,
    system: str | None = None,
    image_path: str | None = None,
    user: str = "agent",
    generate_password: bool = False,
    distribution: str | None = None,
    cpus: int | None = None,
    memory_mb: int | None = None,
    disk_gb: int | None = None,
    start: bool = True,
    headless: bool = False,
    progress: ProgressFn | None = None,
) -> CreateResult:
    clean = name.strip()
    if not clean:
        raise ValueError("name must not be empty")
    if any(v.name.lower() == clean.lower() for v in await vms.list_vms()):
        raise ValueError(f"A VM named {clean!r} already exists")
    entry = CATALOG.get(system) if system else None
    if system and entry is None:
        raise ValueError(f"Unknown system {system!r}. Choose one of: {', '.join(CATALOG)} (or pass image_path).")

    checksum = "not applicable"
    if image_path:
        path = Path(image_path).expanduser().resolve()
        if not path.is_file():
            raise FileNotFoundError(f"No such image: {path}")
        kind = "ipsw" if path.suffix.lower() == ".ipsw" else "iso"
        dist = distribution or (entry.distribution if entry else ("macos" if kind == "ipsw" else "linux"))
        defaults = entry.defaults if entry else {"cpus": 4, "memory_mb": 8192 if kind == "ipsw" else 4096, "disk_gb": 64}
    elif entry:
        image = await entry.resolver()
        if progress:
            await progress(0, image.size, f"Fetching {image.name}")
        path = await download(image, progress)
        checksum = "verified" if image.sha256 else "unavailable"
        kind, dist, defaults = image.kind, image.distribution, entry.defaults
    else:
        raise ValueError("Pass system (see vm_systems) or image_path.")

    if generate_password and (kind != "iso" or (dist or "").lower() != "ubuntu" and "ubuntu" not in Path(str(path)).name.lower()):
        raise ValueError("generate_password and unattended installation are supported only for Ubuntu ISOs.")

    cpus = cpus or defaults.get("cpus", 4)
    memory_mb = memory_mb or defaults.get("memory_mb", 4096)

    async def ok(*args: str, timeout: float = 120.0) -> None:
        result = await run_prlctl(*args, timeout=timeout)
        if not result.ok:
            raise PrlCommandError(result)

    if kind == "ipsw":
        if progress:
            await progress(0, None, "Creating the macOS VM (Parallels unpacks the restore image; this takes a few minutes)")
        await ok("create", clean, "-o", "macos", "--restore-image", str(path), timeout=3600.0)
    else:
        await ok("create", clean, "--distribution", dist)
        if disk_gb or defaults.get("disk_gb"):
            size_mb = int((disk_gb or defaults["disk_gb"]) * 1024)
            await ok("set", clean, "--device-set", "hdd0", "--size", str(size_mb))
        await ok("set", clean, "--device-set", "cdrom0", "--image", str(path), "--connect")
    await ok("set", clean, "--cpus", str(cpus), "--memsize", str(memory_mb))
    if headless:
        await ok("set", clean, "--startup-view", "headless")
    uuid = None
    try:
        uuid = await vms.resolve(clean)
    except Exception:
        pass

    if generate_password:
        from . import secrets
        from .autoinstall import build_seed
        from .credentials import generate

        if not uuid:
            uuid = await vms.resolve(clean)
        pw = generate()
        await secrets.set_password(uuid, user, pw)
        seed_iso = await build_seed(uuid, user, pw, clean)
        await ok("set", clean, "--device-add", "cdrom", "--image", str(seed_iso), "--connect")
        # The first boot of the installed system installs Parallels Tools from this disc.
        from .manage import tools_iso_path

        tools = tools_iso_path("linux", arm=_arm())
        if tools is not None:
            await ok("set", clean, "--device-add", "cdrom", "--image", str(tools), "--connect")
        # Boot the disk first once it has a system, so the installer never runs twice.
        await run_prlctl("set", clean, "--device-bootorder", "hdd0 cdrom0", timeout=60.0)

    started = False
    if start:
        await ok("start", clean, timeout=600.0)
        started = True
    if generate_password:
        steps = [
            f"Unattended Ubuntu install is running with user '{user}' and a generated password.",
            "The password is saved securely in VMBridge. You never need to type or see it.",
            "Call vm_finish_install about every 2 minutes. Early on it accepts the installer's one-time autoinstall confirmation; "
            "the installed system then installs Parallels Tools on first boot and reboots once.",
            "When vm_finish_install reports finished=true the discs are detached and the seed is deleted. Then vm_sign_in.",
        ]
    elif kind == "ipsw":
        steps = [
            "Take a screenshot (vm_screenshot) to see Setup Assistant, then drive it with vm_click/vm_type/vm_key.",
            "When the desktop appears, install Parallels Tools (vm_install_tools) so commands and files work.",
        ]
    else:
        steps = [
            "The installer is booting. Take a screenshot (vm_screenshot) and drive it with vm_click/vm_type/vm_key.",
            "After installing, eject the ISO (vm_configure is not needed: just reboot when asked), sign in, then vm_install_tools.",
            "Store the account password for vm_sign_in: vmbridge password set <vm>.",
        ]

    msg = f"Created {clean} ({cpus} CPUs, {memory_mb} MB) from {path.name}" + (" and started it." if started else ".")
    if checksum == "unavailable":
        msg += " The vendor publishes no checksum for this image, so the download was not verified."
    if generate_password:
        msg += f" Attached unattended install seed with user '{user}'."
    return CreateResult(
        name=clean, uuid=uuid, system=system, image=str(path), checksum=checksum, started=started,
        message=msg,
        next_steps=steps,
    )
