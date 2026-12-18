"""Guest desktop helpers: windows, launching apps, and file-name search.

The scripts are built and parsed here so the tools stay thin and the tests do
not need a VM. Each guest prints tab-separated lines. Arguments are quoted for
the guest shell (``shlex.quote`` or PowerShell single quotes); a file name or
app name is data, not a command.
"""

from __future__ import annotations

import asyncio
import re
import shlex
from typing import Any, Literal

from .computer import Geometry
from .guest import GuestExecResult, GuestService, ps_quote

OpenKind = Literal["app", "url"]
_URL = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*://\S+$")
_LINUX_WINDOW_ID = re.compile(r"^0x[0-9a-fA-F]+$")
_WINDOWS_PID = re.compile(r"^[0-9]{1,10}$")
_MAC_INDEX = re.compile(r"^[0-9]{1,6}$")
MAX_LABEL = 200
MAX_RESULTS = 200
FIND_DEPTH = 6


class DesktopError(ValueError):
    """The guest desktop request cannot be done, or its arguments are unusable."""


NO_DESKTOP_SESSION = "no logged-in desktop session"
NO_DESKTOP_HINT = (
    "no logged-in desktop session. Use vm_sign_in if a password is stored, or sign in at the guest's login screen."
)
WMCTRL_INSTALL = "install wmctrl in the guest: sudo apt install wmctrl"


def _label(value: str | None, *, what: str) -> str:
    text = (value or "").strip()
    if not text:
        if what == "name":
            raise DesktopError("name must not be empty. Pass the file name to search for.")
        raise DesktopError(f"{what} must not be empty.")
    if len(text) > MAX_LABEL or any(ch in text for ch in "\n\r\x00"):
        raise DesktopError(f"{what} must be one line, at most {MAX_LABEL} characters.")
    return text


def _file_name(name: str) -> str:
    text = _label(name, what="name")
    if "/" in text or "\\" in text or text in {".", ".."}:
        raise DesktopError("name is a file name, not a path. Pass root for the folder to search.")
    return text


def _root(root: str | None) -> str | None:
    if root is None or not str(root).strip():
        return None
    text = str(root).strip()
    if len(text) > 500 or any(ch in text for ch in "\n\r\x00"):
        raise DesktopError("root is not a usable path.")
    return text


def classify_open(target: str, kind: Literal["auto", "app", "url"]) -> tuple[str, OpenKind]:
    """Decide whether ``target`` is an app name or a URL."""

    text = _label(target, what="target")
    if kind == "url" or (kind == "auto" and _URL.match(text)):
        if not _URL.match(text):
            raise DesktopError("A URL must look like https://example.com (a scheme, then ://).")
        if len(text) > 2000:
            raise DesktopError("That URL is too long.")
        return text, "url"
    return text, "app"


def find_pattern(name: str, *, exact: bool) -> str:
    """A ``find -name`` / ``-Filter`` pattern. Globs the caller typed are kept."""

    text = _file_name(name)
    if any(ch in text for ch in "*?["):
        return text
    return text if exact else f"*{text}*"


def window_matches(window: dict[str, Any], query: str) -> bool:
    """True when ``query`` is part of the window's app, title, or class. Case-insensitive."""

    needle = " ".join(query.split()).casefold()
    if not needle:
        return False
    for key in ("app", "title", "class"):
        value = window.get(key)
        if isinstance(value, str) and needle in " ".join(value.split()).casefold():
            return True
    return False


def parse_windows(stdout: str) -> list[dict[str, Any]]:
    """Tab-separated ``app, title, focused, id, class`` lines. Bad lines are skipped."""

    windows: list[dict[str, Any]] = []
    for line in stdout.splitlines():
        if not line.strip() or line.startswith("#"):
            continue
        parts = line.split("\t")
        if len(parts) < 3:
            continue
        app, title, flag = parts[0].strip(), parts[1].strip(), parts[2].strip()
        if not app and not title:
            continue
        windows.append(
            {
                "app": app,
                "title": title,
                "focused": flag == "1",
                "id": parts[3].strip() if len(parts) > 3 and parts[3].strip() else None,
                "class": parts[4].strip() if len(parts) > 4 and parts[4].strip() else None,
            }
        )
    return windows


def parse_paths(stdout: str) -> list[str]:
    return [line.strip() for line in stdout.splitlines() if line.strip()]


def cursor_report(geometry: Geometry, point: tuple[int, int] | None) -> dict[str, Any]:
    """Pointer position in the screenshot grid the agent has been using."""

    described = geometry.describe()
    if point is None:
        return {
            "known": False,
            "message": (
                "The pointer has not been moved or clicked by this server yet, so its position is unknown. "
                "Click or move it, or pass coordinates."
            ),
            **described,
        }
    x, y = geometry.to_shot(point[0], point[1])
    return {"known": True, "x": x, "y": y, "screen_x": point[0], "screen_y": point[1], **described}


def _failure(result: GuestExecResult, fallback: str) -> str:
    detail = (result.stderr or result.stdout or "").strip()
    if result.note:
        detail = f"{detail} ({result.note})" if detail else result.note
    return detail or fallback


def explain_windows_failure(result: GuestExecResult, fallback: str) -> str:
    """Turn a Linux wmctrl failure into one sentence the caller can act on."""

    text = f"{result.stderr or ''}\n{result.stdout or ''}"
    lowered = text.lower()
    note = (result.note or "").lower()
    if (
        NO_DESKTOP_SESSION in lowered
        or "open display" in lowered
        or "nobody is signed in" in note
        or "without a desktop session" in note
    ):
        return NO_DESKTOP_HINT
    if WMCTRL_INSTALL in text or "wmctrl is not installed" in lowered or ("wmctrl" in lowered and "not found" in lowered):
        return WMCTRL_INSTALL
    return _failure(result, fallback)


async def _windows_error(uuid: str, result: GuestExecResult, fallback: str) -> str:
    message = explain_windows_failure(result, fallback)
    if message == WMCTRL_INSTALL:
        from .guest_packages import install_offer

        return await install_offer(uuid, "wmctrl", WMCTRL_INSTALL)
    return message


def _family(family: str) -> str:
    if family not in {"macos", "linux", "windows"}:
        raise DesktopError(
            f"This guest OS ({family}) has no desktop helper. Use vm_screenshot and vm_run for it."
        )
    return family


# -- scripts -----------------------------------------------------------------------


_MACOS_LIST = r"""osascript <<'APPLESCRIPT'
on sanitize(value)
  set AppleScript's text item delimiters to {tab, return, linefeed}
  set parts to text items of (value as text)
  set AppleScript's text item delimiters to " "
  set cleaned to parts as text
  set AppleScript's text item delimiters to ""
  return cleaned
end sanitize
tell application "System Events"
  set frontName to ""
  try
    set frontName to name of first application process whose frontmost is true
  end try
  set output to ""
  repeat with proc in (every application process whose background only is false)
    set rawName to name of proc
    set appName to my sanitize(rawName)
    set winCount to 0
    try
      set winCount to count of windows of proc
    end try
    if winCount is 0 then
      set flag to "0"
      if rawName is frontName then set flag to "1"
      set output to output & appName & tab & "" & tab & flag & tab & "" & linefeed
    else
      repeat with i from 1 to winCount
        set winTitle to ""
        try
          set winTitle to my sanitize(name of window i of proc)
        end try
        set flag to "0"
        if rawName is frontName and i is 1 then set flag to "1"
        set output to output & appName & tab & winTitle & tab & flag & tab & (i as text) & linefeed
      end repeat
    end if
  end repeat
  return output
end tell
APPLESCRIPT"""

_LINUX_LIST = r"""python3 - <<'PY'
import os, shutil, subprocess, sys
if not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
    sys.stderr.write("no logged-in desktop session\n")
    sys.exit(3)
if not shutil.which("wmctrl"):
    sys.stderr.write("install wmctrl in the guest: sudo apt install wmctrl\n")
    sys.exit(3)
try:
    raw = subprocess.check_output(["wmctrl", "-lx"], text=True, stderr=subprocess.PIPE, timeout=10)
except subprocess.CalledProcessError as exc:
    err = (exc.stderr or "").strip()
    if "display" in err.lower() or "wayland" in err.lower():
        sys.stderr.write("no logged-in desktop session\n")
    else:
        sys.stderr.write("wmctrl failed: %s\n" % (err or exc))
    sys.exit(1)
except Exception as exc:
    sys.stderr.write("wmctrl failed: %s\n" % exc)
    sys.exit(1)

def as_int(value):
    try:
        return int(value, 16)
    except ValueError:
        return None

active = None
if shutil.which("xprop"):
    try:
        prop = subprocess.check_output(["xprop", "-root", "_NET_ACTIVE_WINDOW"], text=True, stderr=subprocess.DEVNULL, timeout=5)
        for token in prop.replace(",", " ").split():
            if token.startswith("0x"):
                active = as_int(token)
                break
    except Exception:
        active = None

def norm(value):
    return " ".join(value.replace("\t", " ").split())

for line in raw.splitlines():
    parts = line.split(None, 4)
    if len(parts) < 4:
        continue
    wid, _desk, _host, klass = parts[:4]
    title = parts[4] if len(parts) > 4 else ""
    app = klass.split(".")[-1] or klass
    focused = "1" if active is not None and as_int(wid) == active else "0"
    sys.stdout.write("%s\t%s\t%s\t%s\t%s\n" % (norm(app), norm(title), focused, wid, norm(klass)))
PY"""

_WINDOWS_LIST = r"""
Add-Type -TypeDefinition @'
using System;
using System.Runtime.InteropServices;
public class PmcpDesk {
  [DllImport("user32.dll")] public static extern IntPtr GetForegroundWindow();
  [DllImport("user32.dll")] public static extern uint GetWindowThreadProcessId(IntPtr hWnd, out uint pid);
}
'@
$fg = [PmcpDesk]::GetForegroundWindow()
$fgPid = [uint32]0
[PmcpDesk]::GetWindowThreadProcessId($fg, [ref]$fgPid) | Out-Null
Get-Process | Where-Object { $_.MainWindowHandle -ne 0 -and $_.MainWindowTitle } | ForEach-Object {
  $name = ($_.ProcessName -replace "[\t\r\n]", " ")
  $title = ($_.MainWindowTitle -replace "[\t\r\n]", " ")
  $flag = if ($_.Id -eq $fgPid) { "1" } else { "0" }
  "$name`t$title`t$flag`t$($_.Id)"
}
""".strip()


def windows_script(family: str) -> str:
    family = _family(family)
    if family == "macos":
        return _MACOS_LIST
    if family == "linux":
        return _LINUX_LIST
    return _WINDOWS_LIST


def _applescript_string(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def focus_script(family: str, *, app: str | None, title: str | None, window_id: str | None) -> str:
    """A guest script that raises one window. At least one selector is required."""

    family = _family(family)
    app = _label(app, what="focus_app") if app else None
    title = _label(title, what="focus_title") if title else None
    window_id = window_id.strip() if window_id and window_id.strip() else None
    if window_id and (len(window_id) > 64 or any(ch in window_id for ch in "\n\r\x00")):
        raise DesktopError("focus_id is not a window id from vm_windows.")
    if not any((app, title, window_id)):
        raise DesktopError("Pass focus_app, focus_title, or focus_id (the id from vm_windows).")

    if family == "linux":
        if window_id:
            if not _LINUX_WINDOW_ID.match(window_id):
                raise DesktopError("On Linux, focus_id must be the 0x window id from vm_windows.")
            command = f"wmctrl -ia {shlex.quote(window_id)}"
        elif title:
            command = f"wmctrl -a {shlex.quote(title)}"
        else:
            command = f"wmctrl -x -a {shlex.quote(app or '')}"
        return (
            'if [ -z "${DISPLAY:-}${WAYLAND_DISPLAY:-}" ]; then '
            "echo 'no logged-in desktop session' >&2; exit 3; fi\n"
            "if ! command -v wmctrl >/dev/null 2>&1; then "
            "echo 'install wmctrl in the guest: sudo apt install wmctrl' >&2; exit 3; fi\n"
            + command
        )

    if family == "windows":
        if window_id:
            if not _WINDOWS_PID.match(window_id):
                raise DesktopError("On Windows, focus_id must be the process id from vm_windows.")
            return (
                "$ws = New-Object -ComObject WScript.Shell; "
                f"if (-not $ws.AppActivate({int(window_id)})) {{ throw 'Could not focus that window.' }}"
            )
        needle = title or app or ""
        return (
            "$ws = New-Object -ComObject WScript.Shell; "
            f"if (-not $ws.AppActivate({ps_quote(needle)})) {{ throw 'No window matched that title.' }}"
        )

    # macOS. focus_id is the 1-based window index within that app, from the listing.
    lines: list[str] = []
    if app:
        lines.append(f"tell application {_applescript_string(app)} to activate")
    if title or window_id:
        if window_id and not _MAC_INDEX.match(window_id):
            raise DesktopError("On macOS, focus_id must be the window index from vm_windows, and focus_app is required.")
        if window_id and not app:
            raise DesktopError("On macOS, focus_id is an index into one app. Pass focus_app as well.")
        target = f"first window whose name contains {_applescript_string(title)}" if title else f"window {int(window_id)}"
        process = _applescript_string(app) if app else ""
        if app:
            lines.append(
                "tell application \"System Events\" to tell process "
                + process
                + f" to set frontmost to true"
            )
            lines.append(
                "tell application \"System Events\" to tell process "
                + process
                + f" to perform action \"AXRaise\" of {target}"
            )
        else:
            quoted = _applescript_string(title or "")
            lines.append(
                "tell application \"System Events\"\n"
                "  set matched to false\n"
                "  repeat with proc in (every application process whose background only is false)\n"
                f"    if exists (first window of proc whose name contains {quoted}) then\n"
                "      set frontmost of proc to true\n"
                f"      perform action \"AXRaise\" of (first window of proc whose name contains {quoted})\n"
                "      set matched to true\n"
                "      exit repeat\n"
                "    end if\n"
                "  end repeat\n"
                "  if matched is false then error \"No window title matched\"\n"
                "end tell"
            )
    return "osascript " + " ".join("-e " + shlex.quote(line) for line in lines)


def open_script(family: str, target: str, kind: OpenKind) -> str:
    family = _family(family)
    if family == "macos":
        quoted = shlex.quote(target)
        return f"open {quoted}" if kind == "url" else f"open -a {quoted}"
    if family == "linux":
        quoted = shlex.quote(target)
        if kind == "url":
            return (
                "if ! command -v xdg-open >/dev/null 2>&1; then "
                "echo 'xdg-open is not installed in the guest.' >&2; exit 3; fi\n"
                "before=$(wmctrl -l 2>/dev/null | wc -l | tr -d ' ')\n"
                f"setsid xdg-open {quoted} >/dev/null 2>&1 < /dev/null &\n"
                "sleep 0.5\n"
                "after=$(wmctrl -l 2>/dev/null | wc -l | tr -d ' ')\n"
                'if [ -n "$after" ] && [ -n "$before" ] && [ "$after" -gt "$before" ] 2>/dev/null; then echo launched; exit 0; fi\n'
                "echo 'The URL did not open a window. A signed-in desktop is required.' >&2\n"
                "exit 1"
            )
        # pgrep -x matches the process name, not this script's command line, so a
        # hostile name cannot make the check succeed by matching the shell itself.
        return (
            f"name={quoted}\n"
            "launched() {\n"
            '  if pgrep -x -- "$name" >/dev/null 2>&1; then return 0; fi\n'
            # Many launchers hand off to a helper and exit (gnome-terminal starts
            # gnome-terminal-server), and Linux cuts process names to 15 characters.
            "  if ps -eo comm= 2>/dev/null | awk -v n=\"$name\" '{c=$0; sub(/.*\\//, \"\", c); "
            "h=substr(n \"-\", 1, 15); if (c == substr(n, 1, 15) || index(c, n \"-\") == 1 || index(c, h) == 1) f=1} "
            "END {exit !f}'; then return 0; fi\n"
            '  if command -v wmctrl >/dev/null 2>&1 && wmctrl -lx 2>/dev/null | grep -Fqi -- "$name"; then return 0; fi\n'
            "  return 1\n"
            "}\n"
            'if command -v gtk-launch >/dev/null 2>&1; then gtk-launch "$name" >/dev/null 2>&1 || true; sleep 0.3; fi\n'
            "if launched; then echo launched; exit 0; fi\n"
            'if command -v "$name" >/dev/null 2>&1; then setsid "$name" >/dev/null 2>&1 < /dev/null & sleep 0.4; fi\n'
            "if launched; then echo launched; exit 0; fi\n"
            'echo "Could not launch $name. Pass an executable name, or a .desktop id for gtk-launch." >&2\n'
            "exit 1"
        )
    return f"Start-Process -FilePath {ps_quote(target)}"


def find_files_script(family: str, name: str, *, root: str | None, limit: int, exact: bool) -> str:
    family = _family(family)
    pattern = find_pattern(name, exact=exact)
    limit = max(1, min(int(limit), MAX_RESULTS))
    folder = _root(root)
    if family == "windows":
        root_expr = ps_quote(folder) if folder else "$env:USERPROFILE"
        return (
            f"$root = {root_expr}\n"
            "$matches = @(Get-ChildItem -LiteralPath $root -Recurse -Depth "
            f"{FIND_DEPTH} -Filter {ps_quote(pattern)} -ErrorAction SilentlyContinue | "
            f"Select-Object -First {limit} -ExpandProperty FullName)\n"
            "$matches"
        )
    root_expr = shlex.quote(folder) if folder else '"$HOME"'
    return (
        f"find {root_expr} -maxdepth {FIND_DEPTH} -name {shlex.quote(pattern)} -print 2>/dev/null | "
        f"head -n {limit}"
    )


# -- running them ------------------------------------------------------------------


async def wait_for_window(
    guest: GuestService,
    uuid: str,
    query: str,
    *,
    timeout_s: float,
    pause: Any = None,
) -> dict[str, Any]:
    """Poll :func:`windows` until one app, title, or class contains ``query``.

    A missing ``wmctrl`` or a signed-out desktop raises the same error as
    :func:`windows` on the first try. The returned dict is that listing plus
    ``matched``.
    """

    needle = " ".join(query.split())
    if not needle:
        raise DesktopError("until_window needs a window title or app name.")
    pause = pause or asyncio.sleep
    deadline = asyncio.get_running_loop().time() + max(0.0, float(timeout_s))
    last: dict[str, Any] = {"action": "list", "windows": [], "matched": False}
    while True:
        last = await windows(guest, uuid)
        matched = [window for window in last.get("windows") or [] if window_matches(window, needle)]
        last = {**last, "matched": bool(matched)}
        if matched or asyncio.get_running_loop().time() >= deadline:
            return last
        await pause(1.0)


async def windows(
    guest: GuestService,
    uuid: str,
    *,
    focus_app: str | None = None,
    focus_title: str | None = None,
    focus_id: str | None = None,
) -> dict[str, Any]:
    """List the guest's windows. When a focus selector is set, raise that window first."""

    family = _family(await guest.vms.os_family(uuid))
    action = "list"
    if any(value and str(value).strip() for value in (focus_app, focus_title, focus_id)):
        script = focus_script(family, app=focus_app, title=focus_title, window_id=focus_id)
        focused = await guest.run_shell(uuid, script, timeout=20)
        if not focused.ok:
            raise DesktopError(await _windows_error(uuid, focused, "Could not focus that window."))
        action = "focus"
    listed = await guest.run_shell(uuid, windows_script(family), timeout=25)
    if not listed.ok:
        raise DesktopError(await _windows_error(uuid, listed, "Could not list windows."))
    return {"action": action, "os_family": family, "windows": parse_windows(listed.stdout), "note": listed.note}


async def open_target(guest: GuestService, uuid: str, target: str, *, kind: Literal["auto", "app", "url"]) -> dict[str, Any]:
    family = _family(await guest.vms.os_family(uuid))
    text, chosen = classify_open(target, kind)
    if family in {"linux", "macos"}:
        session = await guest.session(uuid)
        if session is None or not session.signed_in:
            raise DesktopError(NO_DESKTOP_HINT)
    result = await guest.run_shell(uuid, open_script(family, text, chosen), timeout=20)
    if not result.ok:
        detail = _failure(result, f"Could not open {text!r}.")
        if family in {"linux", "macos"} and (
            NO_DESKTOP_SESSION in detail.lower() or "nobody is signed in" in (result.note or "").lower()
        ):
            raise DesktopError(NO_DESKTOP_HINT)
        raise DesktopError(detail)
    if family == "linux" and "launched" not in (result.stdout or ""):
        raise DesktopError(f"Could not confirm that {text!r} launched.")
    return {"opened": text, "kind": chosen, "os_family": family, "note": result.note, "verified": True}


async def find_files(
    guest: GuestService,
    uuid: str,
    name: str,
    *,
    root: str | None = None,
    limit: int = 40,
    exact: bool = False,
) -> dict[str, Any]:
    family = _family(await guest.vms.os_family(uuid))
    capped = max(1, min(int(limit), MAX_RESULTS))
    result = await guest.run_shell(uuid, find_files_script(family, name, root=root, limit=capped, exact=exact), timeout=30)
    if not result.ok:
        raise DesktopError(_failure(result, "Could not search for files."))
    paths = parse_paths(result.stdout)
    return {
        "name": name,
        "root": root or ("home" if family != "windows" else "%USERPROFILE%"),
        "paths": paths,
        "truncated": len(paths) >= capped,
        "note": result.note,
    }
