"""The guest's clipboard, read and written from inside the guest.

Uses whatever the guest has: ``wl-copy``/``wl-paste`` or ``xclip``/``xsel`` on
Linux. Reading and writing both fall back to GTK through
XWayland (a Wayland client cannot own the clipboard without keyboard focus, but
an X11 client can, and Mutter bridges X11 selections to Wayland). macOS uses
``pbcopy``/``pbpaste`` in the console user's session; Windows uses PowerShell.

With Parallels clipboard sharing on, the guest clipboard is mirrored to the Mac
clipboard by Parallels Tools, so setting one sets the other.
"""

from __future__ import annotations

from .guest import GuestService, ps_quote
from .guest_packages import install_offer

NO_DESKTOP_SESSION = "no logged-in desktop session"
CLIPBOARD_INSTALL = "install wl-clipboard or xclip in the guest: sudo apt install wl-clipboard"

LINUX_SET = r'''
import os, shutil, subprocess, sys, glob
data = sys.stdin.buffer.read()
if not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
    print("no logged-in desktop session", file=sys.stderr); sys.exit(3)
def run(argv, **kw):
    return subprocess.run(argv, input=data, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10, **kw).returncode == 0
if os.environ.get("WAYLAND_DISPLAY") and shutil.which("wl-copy") and run(["wl-copy"]): print("wl-copy"); sys.exit(0)
if shutil.which("xclip") and run(["xclip", "-selection", "clipboard", "-i"]): print("xclip"); sys.exit(0)
if shutil.which("xsel") and run(["xsel", "--clipboard", "--input"]): print("xsel"); sys.exit(0)
env = dict(os.environ, GDK_BACKEND="x11", DISPLAY=os.environ.get("DISPLAY") or ":0")
auth = sorted(glob.glob(f"/run/user/{os.getuid()}/.mutter-Xwaylandauth.*")) or [p for p in (os.path.expanduser("~/.Xauthority"), f"/run/user/{os.getuid()}/gdm/Xauthority") if os.path.exists(p)]
if auth: env["XAUTHORITY"] = auth[-1]
holder = r"""
import gi, sys
gi.require_version("Gtk", "3.0")
from gi.repository import Gtk, Gdk, GLib
text = sys.stdin.buffer.read().decode("utf-8", "replace")
cb = Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD)
cb.set_text(text, -1)
cb.store()
def still_ours():
    if cb.wait_for_text() != text:
        Gtk.main_quit()
    return True
GLib.timeout_add(1500, still_ours)
GLib.timeout_add_seconds(3600, Gtk.main_quit)
Gtk.main()
"""
try:
    p = subprocess.Popen([sys.executable, "-c", holder], stdin=subprocess.PIPE, env=env, start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    p.stdin.write(data); p.stdin.close()
except Exception as exc:
    print("install wl-clipboard or xclip in the guest: sudo apt install wl-clipboard", file=sys.stderr); sys.exit(3)
import time; time.sleep(0.4)
print("gtk-x11")
'''

LINUX_GET = r'''
import glob, os, shutil, subprocess, sys
def out(argv):
    try:
        r = subprocess.run(argv, capture_output=True, timeout=8)
    except Exception:
        return None
    return r.stdout if r.returncode == 0 else None
if not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
    print("no logged-in desktop session", file=sys.stderr); sys.exit(3)
candidates = []
if os.environ.get("WAYLAND_DISPLAY") and shutil.which("wl-paste"):
    candidates.append(["wl-paste", "--no-newline"])
if shutil.which("xclip"):
    candidates.append(["xclip", "-selection", "clipboard", "-o"])
if shutil.which("xsel"):
    candidates.append(["xsel", "--clipboard", "--output"])
for argv in candidates:
    got = out(argv)
    if got is not None:
        sys.stdout.buffer.write(got); sys.exit(0)
# No CLI tool, or none could read: ask GTK through XWayland, the same path vm_clipboard uses to set it.
env = dict(os.environ, GDK_BACKEND="x11", DISPLAY=os.environ.get("DISPLAY") or ":0")
auth = sorted(glob.glob(f"/run/user/{os.getuid()}/.mutter-Xwaylandauth.*")) or [p for p in (os.path.expanduser("~/.Xauthority"), f"/run/user/{os.getuid()}/gdm/Xauthority") if os.path.exists(p)]
if auth: env["XAUTHORITY"] = auth[-1]
reader = r"""
import sys
try:
    import gi
    gi.require_version("Gtk", "3.0")
    from gi.repository import Gtk, Gdk
except Exception:
    sys.exit(4)
if not Gtk.init_check([])[0]:
    sys.exit(5)
text = Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD).wait_for_text()
sys.stdout.buffer.write((text or "").encode("utf-8"))
"""
try:
    r = subprocess.run([sys.executable, "-c", reader], capture_output=True, timeout=8, env=env)
    code = r.returncode
except Exception:
    code = 4
if code == 0:
    sys.stdout.buffer.write(r.stdout); sys.exit(0)
if code == 5 or candidates:
    print("no logged-in desktop session", file=sys.stderr); sys.exit(3)
print("install wl-clipboard or xclip in the guest: sudo apt install wl-clipboard", file=sys.stderr); sys.exit(3)
'''


class ClipboardError(RuntimeError):
    """The guest clipboard could not be used."""


def explain_clipboard_failure(stderr: str, note: str | None = None, *, fallback: str = "could not read the guest clipboard") -> str:
    """One actionable sentence for a failed Linux clipboard read or write."""

    text = stderr or ""
    lowered = text.lower()
    note_l = (note or "").lower()
    if (
        NO_DESKTOP_SESSION in lowered
        or "open display" in lowered
        or "nobody is signed in" in note_l
        or "without a desktop session" in note_l
    ):
        return (
            "no logged-in desktop session. Use vm_sign_in if a password is stored, "
            "or sign in at the guest's login screen."
        )
    if CLIPBOARD_INSTALL in text or "no clipboard tool" in lowered or "wl-clipboard" in lowered:
        return CLIPBOARD_INSTALL
    detail = text.strip()
    if note:
        detail = f"{detail} ({note})" if detail else note
    return detail or fallback


class ClipboardService:
    def __init__(self, guest: GuestService) -> None:
        self._guest = guest

    async def get(self, vm: str) -> str:
        family = await self._guest.vms.os_family(vm)
        if family == "windows":
            result = await self._guest.run_shell(vm, "Get-Clipboard -Raw")
        elif family == "macos":
            result = await self._guest.execute(vm, ["pbpaste"])
        else:
            result = await self._guest.execute(vm, ["python3", "-c", LINUX_GET])
        if not result.ok:
            raise ClipboardError(await self._explain(vm, result.stderr, result.note))
        if family == "windows" and result.ran_as == "SYSTEM" and not result.stdout:
            raise ClipboardError(
                "Parallels runs Windows guest commands as SYSTEM, whose clipboard is not the signed-in user's, so it "
                "reads as empty. Read the text off the screen instead (vm_read_screen), or have the app save it to a "
                "file and use vm_read_file."
            )
        return result.stdout

    async def set(self, vm: str, text: str) -> str:
        family = await self._guest.vms.os_family(vm)
        if family == "windows":
            result = await self._guest.run_shell(vm, f"Set-Clipboard -Value {ps_quote(text)}")
            # Not verifiable from here: SYSTEM's clipboard may not be the user's. Say so.
            method = "powershell (as SYSTEM: the signed-in user may not see it; vm_type is reliable)"
        elif family == "macos":
            result = await self._guest.execute(vm, ["pbcopy"], stdin=text.encode("utf-8"))
            method = "pbcopy"
        else:
            result = await self._guest.execute(vm, ["python3", "-c", LINUX_SET], stdin=text.encode("utf-8"))
            method = result.stdout.strip() or "unknown"
        if not result.ok:
            raise ClipboardError(
                await self._explain(vm, result.stderr, result.note, fallback="could not set the guest clipboard")
            )
        return method

    async def _explain(self, vm: str, stderr: str, note: str | None, *, fallback: str = "could not read the guest clipboard") -> str:
        message = explain_clipboard_failure(stderr, note, fallback=fallback)
        if message == CLIPBOARD_INSTALL:
            return await install_offer(vm, "wl-clipboard", CLIPBOARD_INSTALL)
        return message
