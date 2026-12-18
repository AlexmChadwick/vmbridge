"""Ubuntu NoCloud installation seeds and their explicit completion lifecycle.

SHA-512 crypt follows https://www.akkadia.org/drepper/SHA-crypt.txt.
No plaintext credential is ever written to a seed or passed to hdiutil.
"""
from __future__ import annotations

import asyncio

import hashlib
import json
import re
import secrets
import shutil
import tempfile
from pathlib import Path

from .paths import state_dir, write_private
from .prl import PrlCommandError, run_argv

_ALPHABET = "./0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"


def sha512_crypt(password: str, salt: str | None = None, *, rounds: int = 5000) -> str:
    salt = salt or "".join(secrets.choice(_ALPHABET) for _ in range(16))
    if not re.fullmatch(r"[./0-9A-Za-z]{1,16}", salt) or not 1000 <= rounds <= 999999999:
        raise ValueError("Invalid SHA-512 crypt parameters.")
    key, sb = password.encode(), salt.encode()
    def digest(data: bytes) -> bytes:
        return hashlib.sha512(data).digest()
    def repeat(data: bytes, size: int) -> bytes:
        return (data * (size // len(data) + 1))[:size]
    alt = digest(key + sb + key)
    initial = key + sb + repeat(alt, len(key))
    size = len(key)
    while size:
        initial += alt if size & 1 else key
        size >>= 1
    result = digest(initial)
    p = repeat(digest(key * len(key)), len(key))
    s = repeat(digest(sb * (16 + result[0])), len(sb))
    for i in range(rounds):
        result = digest((p if i & 1 else result) + (s if i % 3 else b"")
                        + (p if i % 7 else b"") + (result if i & 1 else p))
    groups = [(i, (i+21) % 63, (i+42) % 63) for i in range(0, 63, 3)]
    # SHA crypt uses this specific permutation, not RFC base64.
    groups = [(0,21,42),(22,43,1),(44,2,23),(3,24,45),(25,46,4),(47,5,26),
              (6,27,48),(28,49,7),(50,8,29),(9,30,51),(31,52,10),(53,11,32),
              (12,33,54),(34,55,13),(56,14,35),(15,36,57),(37,58,16),(59,17,38),
              (18,39,60),(40,61,19),(62,20,41)]
    encoded = ""
    for a, b, c in groups:
        value = (result[a] << 16) | (result[b] << 8) | result[c]
        for _ in range(4):
            encoded += _ALPHABET[value & 63]
            value >>= 6
    value = result[63]
    for _ in range(2):
        encoded += _ALPHABET[value & 63]
        value >>= 6
    prefix = "" if rounds == 5000 else f"rounds={rounds}$"
    return f"$6${prefix}{salt}${encoded}"


def _root() -> Path:
    root = state_dir() / "install-seeds"
    root.mkdir(mode=0o700, exist_ok=True)
    return root


def manifest(uuid: str) -> Path:
    from .cleanup import orphan_uuid
    return _root() / (orphan_uuid(uuid) + ".json")


def discard_seed(uuid: str) -> None:
    path = manifest(uuid)
    # Never trust a persisted arbitrary host path for deletion.
    (path.parent / f"{path.stem}.iso").unlink(missing_ok=True)
    path.unlink(missing_ok=True)


# First boot of the installed system: install Parallels Tools from the attached Tools disc,
# then reboot once. This makes the guest commandable with no manual step and no password typing.
_TOOLS_SCRIPT = """#!/bin/sh
LOG=/var/log/vmbridge-tools-install.log
M=$(mktemp -d /run/vmbridge-tools.XXXXXX)
found=""
for d in /dev/sr[0-9]*; do
  mount -o ro "$d" "$M" 2>/dev/null || continue
  if [ -x "$M/install" ] && [ -d "$M/installer" ]; then found=1; break; fi
  umount "$M" 2>/dev/null
done
[ -n "$found" ] || { echo "No Parallels Tools disc found" >>"$LOG"; exit 0; }
for attempt in 1 2 3; do
  if "$M/install" --install-unattended-with-deps >>"$LOG" 2>&1; then
    touch /var/lib/vmbridge-tools-done
    umount "$M" 2>/dev/null
    systemctl disable vmbridge-tools.service >/dev/null 2>&1
    systemctl --no-block reboot
    exit 0
  fi
  sleep 60
done
umount "$M" 2>/dev/null
exit 1
"""

_TOOLS_UNIT = """[Unit]
Description=VMBridge first-boot Parallels Tools install
After=network-online.target
Wants=network-online.target
ConditionPathExists=!/var/lib/vmbridge-tools-done

[Service]
Type=oneshot
ExecStart=/usr/local/sbin/vmbridge-tools-install
TimeoutStartSec=2400

[Install]
WantedBy=multi-user.target
"""


def _tools_late_commands() -> list[str]:
    import base64

    script = base64.b64encode(_TOOLS_SCRIPT.encode()).decode()
    unit = base64.b64encode(_TOOLS_UNIT.encode()).decode()
    return [
        f"echo {script} | base64 -d > /target/usr/local/sbin/vmbridge-tools-install",
        "chmod 0755 /target/usr/local/sbin/vmbridge-tools-install",
        f"echo {unit} | base64 -d > /target/etc/systemd/system/vmbridge-tools.service",
        "curtin in-target -- systemctl enable vmbridge-tools.service",
    ]


async def build_seed(uuid: str, user: str, password: str, name: str) -> Path:
    if not re.fullmatch(r"[a-z_][a-z0-9_-]{0,31}", user):
        raise ValueError("Ubuntu user must be a lowercase account name, up to 32 characters.")
    path = manifest(uuid)
    iso = path.with_suffix(".iso")
    hostname = re.sub(r"[^a-z0-9-]", "-", name.lower()).strip("-")[:63] or "ubuntu"
    hashed = sha512_crypt(password)
    marker = f"/var/lib/vmbridge-installed-{path.stem}"
    config = {
        "version": 1, "locale": "en_US.UTF-8", "keyboard": {"layout": "us"},
        "identity": {"hostname": hostname, "username": user, "password": hashed},
        "storage": {"layout": {"name": "direct"}},
        "shutdown": "reboot",
        "late-commands": _tools_late_commands() + [f"curtin in-target -- touch {marker}"],
    }
    try:
        with tempfile.TemporaryDirectory(prefix="seed-", dir=_root()) as tmp:
            folder = Path(tmp)
            write_private(folder / "user-data", "#cloud-config\nautoinstall: " + json.dumps(config) + "\n")
            write_private(folder / "meta-data", json.dumps({"instance-id": uuid, "local-hostname": hostname}) + "\n")
            result = await run_argv("hdiutil", "makehybrid", "-iso", "-joliet", "-default-volume-name", "cidata",
                                    "-o", str(iso), str(folder), timeout=30)
            if not result.ok:
                raise PrlCommandError(result)
        write_private(path, json.dumps({"device": "cdrom1", "installer_device": "cdrom0", "marker": marker, "user": user}))
        return iso
    except BaseException:
        iso.unlink(missing_ok=True)
        raise


def _record(uuid: str) -> dict:
    path = manifest(uuid)
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return {}


def _save_record(uuid: str, record: dict) -> None:
    write_private(manifest(uuid), json.dumps(record))


async def accept_confirmation(computer, uuid: str) -> bool:
    """Accept only the Ubuntu autoinstall disk confirmation, never an arbitrary focused prompt.

    It is accepted at most once per VM, so a guest that boots the installer again can never be
    wiped by a second, unattended "yes".
    """
    from .ocr import recognize_text

    record = _record(uuid)
    try:
        for attempt in range(2):
            shot = await computer.screenshot(uuid, max_size=(10000, 10000))
            lines = await recognize_text(shot.data, accurate=True)
            text = " ".join(line.text for line in lines).lower()
            if "remove the installation medium" in text and "enter" in text:
                await computer.press(uuid, ["Return"])
                return False
            if record.get("confirmed"):
                return False
            if "autoinstall" in text and ("continue" in text or "confirmation" in text) and ("yes" in text or "[y/n]" in text):
                record["confirmed"] = True
                _save_record(uuid, record)
                await computer.type_keys(uuid, "yes", delay_ms=50)
                await computer.press(uuid, ["Return"])
                return True
            # The Ubuntu Desktop installer (24.04+) shows the autoinstall file on a
            # "Review your choices" page and waits for its Install button instead of
            # asking on the console. Only that page, with this seed's identity and
            # late-commands on it, is accepted.
            if "review your choices" in text and "identity" in text and "late-commands" in text:
                buttons = [line for line in lines if line.text.strip().lower() == "install"]
                if buttons:
                    button = max(buttons, key=lambda line: line.y)
                    x, y = shot.geometry.to_screen(*button.center)
                    record["confirmed"] = True
                    _save_record(uuid, record)
                    await computer.click(uuid, x, y)
                    return True
                return False
            # The live session can open in the GNOME Activities overview, which shrinks the
            # installer to an unreadable thumbnail. Escape only closes the overview; look again.
            if attempt == 0 and "type to search" in text:
                await computer.press(uuid, ["Escape"])
                await asyncio.sleep(1.5)
                continue
            break
    except Exception:
        return False
    return False


def _installer_discs(status) -> list[str]:
    """Seed and Tools discs this VM picked up from an unattended install."""

    names: list[str] = []
    for name, info in sorted((getattr(status, "optical_discs", None) or {}).items()):
        image = str((info or {}).get("image", "")).lower()
        if name != "cdrom0" and ("install-seeds" in image or "prl-tools" in image):
            names.append(name)
    return names


async def finish(guest, computer, uuid: str) -> dict:
    path = manifest(uuid)
    if not path.exists():
        return {"finished": True, "message": "No installation seed remains for this VM."}
    # The marker is written only in the installed target, and /run/casper rules out
    # the installer environment. Tools must answer after the installed OS boots.
    marker = f"/var/lib/vmbridge-installed-{path.stem}"
    try:
        probe = await guest.execute(uuid, ["sh", "-c", f"test ! -d /run/casper && test -f {marker}"], admin=True, timeout=4, retries=0)
    except Exception:
        probe = None
    if probe is None or not probe.ok:
        accepted = await accept_confirmation(computer, uuid)
        return {"finished": False, "confirmation_accepted": accepted,
                "message": "Installation is still running or the installed guest has not booted with Parallels Tools yet "
                           "(the first boot installs Tools and reboots once). Call vm_finish_install again in a few minutes."}
    from .discs import disconnect

    try:
        status = await guest.vms.status(uuid)
        extra = _installer_discs(status)
    except Exception:
        extra = []
    for name in extra or [str(_record(uuid).get("device", "cdrom1"))]:
        await disconnect(guest, uuid, name, remove=True)
    await disconnect(guest, uuid, "cdrom0")
    discard_seed(uuid)
    return {"finished": True, "message": "Installed Ubuntu verified with Parallels Tools running. Ejected and detached the seed, Tools and installer discs, and removed the host seed."}
